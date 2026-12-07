"""
Set Stripe up for Aymetrix, from the command line. The key is STRIPE_SECRET_KEY, from the environment or the .env file, like the app's.

    python manage_stripe.py check                what exists in Stripe for this app, and whether the site's own settings and database are ready
                                                 for payments (changes nothing; run it in Render's Shell tab to see what the live site sees)
    python manage_stripe.py setup                create a monthly price for every paid plan and the customer portal's settings
    python manage_stripe.py setup --live         the same on the LIVE account

Safe to run again: whatever is already right is left alone. A key from Stripe's test mode (sk_test_...) works on the test account only,
and a live key is refused unless you say --live, so the real account is never changed by accident. Add --site https://your-site to
set where the customer portal sends people back to (otherwise APP_URL is used).
"""
import argparse
import os
import sys

import billing


def main(argv=None, sdk=None) -> int:
    parser = argparse.ArgumentParser(description="Set Stripe up for Aymetrix.")
    parser.add_argument("command", choices=("check", "setup"))
    parser.add_argument("--live", action="store_true", help="allow changes on the live account (needs a live key)")
    parser.add_argument("--site", default="", help="the site's address, for the customer portal's return link")
    args = parser.parse_args(argv)

    if sdk is None:
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
    if not billing.secret_key():
        print("STRIPE_SECRET_KEY is not set (put it in .env or the environment).")
        return 1
    mode = billing.mode()
    print(f"Stripe account: {mode.upper()} mode")
    if mode == "unknown":
        print(f"That key isn't a usable Stripe secret key: {billing.key_problem()}. It should start with sk_test_ or sk_live_. Nothing was changed.")
        return 1
    if args.command == "setup" and mode == "live" and not args.live:
        print("This is a LIVE key. To change the live account, run it again with --live. Nothing was changed.")
        return 1
    if args.live and mode != "live":
        print("--live is only for a live key (sk_live_...). Nothing was changed.")
        return 1
    real = sdk is None
    sdk = sdk or billing._sdk()
    site = (args.site or os.getenv("APP_URL", "")).strip().rstrip("/")
    failed = False
    try:
        lines = billing.check(sdk) if args.command == "check" else billing.setup_plans(sdk, site)
    except Exception as e:                                       # noqa: BLE001 - say what Stripe answered, in words, rather than a traceback
        lines, failed = ["STRIPE ERROR, so payments can't work yet: " + billing.explain_failure(e)[2]], True
    if args.command == "check" and real:                         # a real run also looks at the site's own settings and database
        lines += billing.check_server()
    for line in lines:
        print(" ", line)
    if failed:
        return 1
    if args.command == "setup":
        print("Done. Next: add the webhook address <your site>/api/billing/webhook in Stripe and put its signing secret in STRIPE_WEBHOOK_SECRET.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
