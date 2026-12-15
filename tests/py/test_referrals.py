"""Invite friends (referrals.py): every member's own /join link, a sign-up through it, the new member's locked $10 that unlocks after
3 paid months of any plan, the inviter's $10 at the same moment (for up to 10 friends), and what Settings and the Admin Center show.
No database: accounts live in the in-memory store, referrals in referrals.MemoryStore."""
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


def bill(n, reason="subscription_cycle", paid=999):
    return {"id": f"in_{n}", "billing_reason": reason, "amount_paid": paid}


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

    def pay(self, uid, *numbers, **kw):
        out = None
        for n in numbers:
            out = referrals.bill_paid(uid, bill(f"{uid}_{n}", **kw)) or out
        return out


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
    def test_a_new_account_through_the_link_is_the_members_referral(self):
        sneha = self.friend()
        row = referrals.store.of_friend(sneha)
        self.assertEqual((row["referrer_id"], row["friend_reward"], row["referrer_reward"], row["paid_months"]), (self.aarya, "locked", "waiting", 0))

    def test_nobody_counts_twice_or_invites_themselves(self):
        sneha = self.friend()
        self.assertFalse(referrals.joined({"id": sneha, "email": "sneha@example.com"}, self.code))             # same account
        again = add_user("other@example.com")
        self.assertFalse(referrals.joined({"id": again, "email": "SNEHA@example.com"}, self.code))             # same address, new account
        self.assertFalse(referrals.joined({"id": self.aarya, "email": "aarya@example.com"}, self.code))        # own link
        self.assertFalse(referrals.joined({"id": again, "email": "x@example.com"}, "ZZZZZZ"))                  # no such code


class Rewards(Base):
    def test_the_rewards_unlock_on_the_third_paid_monthly_bill(self):
        sneha = self.friend()
        self.assertIsNone(self.pay(sneha, 1, 2))
        self.assertEqual(referrals.store.of_friend(sneha)["paid_months"], 2)
        done = self.pay(sneha, 3)
        self.assertEqual((done["friend_reward"], done["referrer_reward"]), ("unlocked", "unlocked"))

    def test_the_same_bill_told_twice_counts_once(self):
        sneha = self.friend()
        for _ in range(5):
            referrals.bill_paid(sneha, bill("same"))
        self.assertEqual(referrals.store.of_friend(sneha)["paid_months"], 1)

    def test_only_a_plans_first_and_monthly_bills_count(self):
        sneha = self.friend()
        self.pay(sneha, 1, 2, 3, reason="subscription_update")                        # a change of plan mid-month
        self.pay(sneha, 4, 5, 6, paid=0)                                               # nothing was paid
        self.pay(sneha, 7, 8, 9, reason="manual")
        self.assertEqual(referrals.store.of_friend(sneha)["paid_months"], 0)
        self.assertIsNotNone(self.pay(sneha, 10, reason="subscription_create") or self.pay(sneha, 11, 12))

    def test_bills_of_people_nobody_invited_are_ignored(self):
        loner = add_user("loner@example.com")
        self.assertIsNone(self.pay(loner, 1, 2, 3))
        self.assertEqual(referrals.store.payments, {})

    def test_the_inviter_is_rewarded_for_ten_friends_and_the_rest_still_show(self):
        friends = [self.friend(f"f{i}@example.com", f"Friend {i}") for i in range(12)]
        results = [self.pay(f, 1, 2, 3) for f in friends]
        self.assertEqual([r["referrer_reward"] for r in results], ["unlocked"] * 10 + ["over_limit"] * 2)
        self.assertTrue(all(r["friend_reward"] == "unlocked" for r in results))       # every friend still gets theirs
        mine = referrals.mine(self.aarya, "https://x")
        self.assertEqual((mine["signed_up"], mine["rewarded"], mine["earned"]), (12, 10, 100))

    def test_a_closed_account_gets_nothing(self):
        sneha = self.friend()
        auth.store.users[sneha]["status"] = "blocked"
        done = self.pay(sneha, 1, 2, 3)
        self.assertEqual((done["friend_reward"], done["referrer_reward"]), ("cancelled", "cancelled"))
        tom = self.friend("tom@example.com", "Tom")
        auth.store.users[self.aarya]["status"] = "deleted"
        done = self.pay(tom, 1, 2, 3)
        self.assertEqual((done["friend_reward"], done["referrer_reward"]), ("unlocked", "cancelled"))

    def test_a_reward_is_given_once_and_only_after_it_unlocks(self):
        sneha = self.friend()
        rid = referrals.store.of_friend(sneha)["id"]
        self.assertFalse(referrals.mark_given(rid, "friend", self.aarya))             # still locked
        self.pay(sneha, 1, 2, 3)
        self.assertTrue(referrals.mark_given(rid, "friend", self.aarya))
        self.assertFalse(referrals.mark_given(rid, "friend", self.aarya))             # already given
        self.assertTrue(referrals.mark_given(rid, "referrer", self.aarya))
        with self.assertRaises(ValueError):
            referrals.mark_given(rid, "someone", self.aarya)


class WhatPagesShow(Base):
    def test_settings_shows_friends_by_short_name_never_email(self):
        sneha = self.friend()
        self.friend("p@example.com", "Priya", status="pending")
        self.pay(sneha, 1)
        mine = referrals.mine(self.aarya, "https://x")
        rows = {f["name"]: f for f in mine["friends"]}
        self.assertEqual(rows["Sneha K."]["stage"], "Paid 1 of 3 months")
        self.assertEqual(rows["Priya"]["stage"], "Waiting for approval")
        self.assertNotIn("@", str(mine["friends"]))

    def test_the_new_member_sees_their_own_locked_reward(self):
        sneha = self.friend()
        self.pay(sneha, 1, 2)
        mine = referrals.mine(sneha, "https://x")
        self.assertEqual(mine["my_reward"], {"from": "Aarya", "status": "locked", "label": "Locked", "paid_months": 2})
        self.pay(sneha, 3)
        self.assertEqual(referrals.mine(sneha, "https://x")["my_reward"]["status"], "unlocked")
        self.assertIsNone(referrals.mine(self.aarya, "https://x")["my_reward"])

    def test_the_admin_list_counts_rewards_waiting_to_be_given(self):
        sneha = self.friend()
        self.pay(sneha, 1, 2, 3)
        out = referrals.admin_list()
        self.assertEqual(out["to_give"], 2)
        self.assertEqual((out["referrals"][0]["friend"]["email"], out["referrals"][0]["referrer"]["email"]), ("sneha@example.com", "aarya@example.com"))


class TheSite(Base):
    def test_the_link_opens_the_sign_up_page_with_the_inviter_named(self):
        client = TestClient(api.app)
        r = client.get(f"/join/{self.code.lower()}", follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (302, f"/register?ref={self.code}"))
        self.assertEqual(r.cookies.get(api.REF_COOKIE), self.code)
        page = client.get("/register").text                                          # the cookie alone is enough
        self.assertIn("<b>Aarya</b> invited you", page)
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

    def test_an_admin_marks_a_reward_given(self):
        sneha = self.friend()
        rid = referrals.store.of_friend(sneha)["id"]
        admin = signed_in_client(60, is_admin=True)
        self.assertEqual(admin.post(f"/api/admin/referrals/{rid}/given", json={"who": "friend"}, headers=FETCH).status_code, 409)
        self.pay(sneha, 1, 2, 3)
        d = admin.post(f"/api/admin/referrals/{rid}/given", json={"who": "friend"}, headers=FETCH).json()
        self.assertEqual((d["status"], d["referrals"][0]["friend_reward"], d["to_give"]), ("success", "given", 1))
        self.assertEqual(admin.post(f"/api/admin/referrals/{rid}/given", json={"who": "x"}, headers=FETCH).status_code, 400)

    def test_the_accounts_list_says_who_invited_each_account(self):
        sneha = self.friend(status="pending")
        users = signed_in_client(60, is_admin=True).get("/api/admin/users").json()["users"]
        self.assertEqual({u["id"]: u["invited_by"] for u in users}[sneha], "aarya@example.com")

    def test_a_paid_bill_from_stripe_reaches_the_count(self):
        sneha = self.friend()
        auth.store.save_subscription(sneha, {"stripe_customer_id": "cus_1", "granted": 0}, 1)
        with mock.patch.object(billing, "sync_customer", return_value="ok"):
            for n in (1, 2, 3):
                billing.process_event({"type": "invoice.paid", "data": {"object": {"customer": "cus_1", **bill(n)}}})
        self.assertEqual(referrals.store.of_friend(sneha)["friend_reward"], "unlocked")


if __name__ == "__main__":
    unittest.main()
