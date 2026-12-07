"""manage_stripe.py: sets Stripe up, and never touches a live account unless asked to. Stripe is a fake; nothing leaves the machine."""
import contextlib
import io
import os
import unittest
from unittest import mock

import _path  # noqa: F401
import manage_stripe
import tiers
from test_billing import FakeStripe, REAL, stripe


def run(argv, key, sdk=None):
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": key}), mock.patch.dict(tiers.TIERS, REAL, clear=True), contextlib.redirect_stdout(out):
        code = manage_stripe.main(argv, sdk=sdk or FakeStripe())
    return code, out.getvalue()


@unittest.skipIf(stripe is None, "the stripe package is not installed here")
class TheCommandLineTool(unittest.TestCase):
    def test_setup_with_a_test_key_creates_the_plans_and_says_what_to_do_next(self):
        sdk = FakeStripe()
        code, text = run(["setup", "--site", "https://aymetrix.example/"], "sk_test_" + "0" * 24, sdk)
        self.assertEqual(code, 0); self.assertIn("TEST mode", text)
        self.assertEqual(len(sdk.asked("Price.create")), 5); self.assertIn("/api/billing/webhook", text)
        self.assertEqual(sdk.asked("Configuration.create")[0]["default_return_url"], "https://aymetrix.example/?billing=portal")

    def test_check_changes_nothing(self):
        sdk = FakeStripe()
        code, text = run(["check"], "sk_test_" + "0" * 24, sdk)
        self.assertEqual(code, 0); self.assertIn("NOT in Stripe yet", text)
        self.assertEqual([n for n, _ in sdk.calls if n != "Subscription.list"], [])

    def test_a_live_key_is_refused_unless_you_say_live_and_nothing_is_changed(self):
        sdk = FakeStripe()
        code, text = run(["setup"], "sk_live_" + "0" * 24, sdk)
        self.assertEqual(code, 1); self.assertIn("--live", text); self.assertEqual(sdk.calls, [])
        code, text = run(["setup", "--live"], "sk_live_" + "0" * 24, sdk)
        self.assertEqual(code, 0); self.assertIn("LIVE mode", text); self.assertEqual(len(sdk.asked("Price.create")), 5)

    def test_checking_a_live_account_needs_no_flag_because_it_changes_nothing(self):
        code, text = run(["check"], "sk_live_" + "0" * 24)
        self.assertEqual(code, 0)

    def test_live_is_only_for_a_live_key(self):
        sdk = FakeStripe()
        code, text = run(["setup", "--live"], "sk_test_" + "0" * 24, sdk)
        self.assertEqual(code, 1); self.assertEqual(sdk.calls, [])

    def test_no_key_or_a_key_that_is_not_a_stripe_key_changes_nothing(self):
        for key in ("", "hunter2"):
            sdk = FakeStripe()
            code, text = run(["setup"], key, sdk)
            self.assertEqual(code, 1, key); self.assertEqual(sdk.calls, [], key); self.assertNotIn("hunter2", text)

    def test_a_key_of_the_wrong_kind_is_named_without_showing_it(self):
        for key, words in (("pk_test_" + "9" * 24, "PUBLISHABLE"), ("whsec_" + "9" * 24, "webhook signing secret")):
            code, text = run(["check"], key)
            self.assertEqual(code, 1, key); self.assertIn(words, text); self.assertNotIn(key, text)

    def test_a_key_stripe_refuses_is_explained_and_is_not_a_traceback(self):
        sdk = FakeStripe()
        refused = stripe.AuthenticationError("Invalid API Key provided: sk_test_********************0000", http_status=401)
        for command in ("check", "setup"):
            with mock.patch.object(sdk.Price, "list", side_effect=refused):
                code, text = run([command], "sk_test_" + "0" * 24, sdk)
            self.assertEqual(code, 1, command); self.assertIn("STRIPE ERROR", text); self.assertIn("REJECTED", text)
            self.assertIn("Invalid API Key provided", text); self.assertNotIn("Traceback", text)


if __name__ == "__main__":
    unittest.main()
