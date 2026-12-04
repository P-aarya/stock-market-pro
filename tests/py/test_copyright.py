"""The copyright line in the bottom-right corner of the screen: "Copyright © 2027 AYEIM LLC. All rights reserved". It is on every page a
person can see (the start page, the sign-in and sign-up pages, the dashboard, Settings and the admin page), once each, fixed to the corner, and
it never blocks a click."""
import re
import unittest

from fastapi.testclient import TestClient

import _path  # noqa: F401
from _accounts import AccountsTestCase, signed_in_client
import api
import auth_pages

LINE = "Copyright © 2027 AYEIM LLC. All rights reserved"
ELEMENT = f'<footer class="copyright">{LINE}</footer>'
FILES = ("dashboard.html", "settings.html", "admin.html", "public.html")


def read(name):
    with open(f"{_path.ROOT}/{name}", encoding="utf-8") as f:
        return f.read()


def rule(page, selector=".copyright"):
    """The first CSS rule for `selector` that is not inside a media query's indented block (the page-wide one)."""
    m = re.search(re.escape(selector) + r"\{([^}]*)\}", page)
    return m.group(1) if m else ""


class TheLine(unittest.TestCase):
    def test_every_page_file_has_it_exactly_once_with_the_exact_wording(self):
        for name in FILES:
            page = read(name)
            self.assertEqual(page.count(ELEMENT), 1, name)
            self.assertEqual(page.count("AYEIM LLC"), 1, name)
            self.assertNotIn("YESJ", page, name)                 # the old company name is gone

    def test_it_sits_in_the_bottom_right_corner_of_the_screen_and_lets_clicks_through(self):
        for name in FILES + ("auth_pages.py",):
            css = rule(read(name))
            for wanted in ("position:fixed", "right:", "bottom:", "pointer-events:none"):
                self.assertIn(wanted, css, f"{name}: {wanted}")
            self.assertNotIn("left:", css, name)
            self.assertNotIn("top:", css, name)

    def test_it_makes_room_for_a_phone_s_notch_and_home_bar(self):
        for name in FILES + ("auth_pages.py",):
            css = rule(read(name))
            self.assertIn("env(safe-area-inset-right)", css, name)
            self.assertIn("env(safe-area-inset-bottom)", css, name)

    def test_on_a_phone_the_dashboard_lifts_it_above_the_tab_bar(self):
        page = read("dashboard.html")
        phone = page[page.index("@media(max-width:960px){\n  body{min-height:100dvh;}"):]
        m = re.search(r"\.copyright\{([^}]*)\}", phone)
        self.assertIsNotNone(m, "the 960px rule should move it")
        self.assertRegex(m.group(1), r"bottom:calc\(\d+px \+ env\(safe-area-inset-bottom\)\)")
        self.assertGreater(int(re.search(r"bottom:calc\((\d+)px", m.group(1)).group(1)), 56, "it has to clear the tab bar")

    def test_it_stays_below_pop_ups_and_the_toast_but_above_the_full_screen_stock_view_on_the_dashboard(self):
        z = lambda css: int(re.search(r"z-index:(\d+)", css).group(1))
        page = read("dashboard.html")
        self.assertGreater(z(rule(page)), z(rule(page, ".fsm")))                                  # still visible over the full-screen stock view
        self.assertLess(z(rule(page)), z(rule(page, "#alert-modal")))                              # a pop-up covers it
        for name in ("settings.html", "admin.html"):
            self.assertLess(z(rule(read(name))), z(rule(read(name), ".toast")), name)             # a message is never hidden by it


class OnTheSignInPages(unittest.TestCase):
    def test_every_server_built_page_has_it_once(self):
        pages = {"login": auth_pages.login_page(), "register": auth_pages.register_page(), "closed": auth_pages.register_page(closed=True),
                 "notice": auth_pages.notice_page("Title", "Message"), "pending": auth_pages.pending_page("a@example.com"),
                 "blocked": auth_pages.blocked_page(), "forgot": auth_pages.forgot_page(), "sent": auth_pages.reset_sent_page("a@example.com", 30),
                 "reset": auth_pages.reset_page("tok"), "expired": auth_pages.reset_expired_page(), "done": auth_pages.reset_done_page(),
                 "confirm": auth_pages.confirm_email_page("tok", "new@example.com"), "link expired": auth_pages.email_link_expired_page(),
                 "changed": auth_pages.email_changed_page("new@example.com")}
        for name, page in pages.items():
            self.assertEqual(page.count(ELEMENT), 1, name)

    def test_the_wording_is_one_constant_shared_by_them(self):
        self.assertEqual(auth_pages.COPYRIGHT, ELEMENT)


class WhenServed(AccountsTestCase, unittest.TestCase):
    def test_signed_out_visitors_see_it_on_the_start_page_and_the_sign_in_and_sign_up_pages(self):
        c = TestClient(api.app, follow_redirects=False)
        for path in ("/", "/login", "/register", "/forgot-password"):
            r = c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertEqual(r.text.count(ELEMENT), 1, path)

    def test_signed_in_people_see_it_on_the_dashboard_and_settings(self):
        c = signed_in_client(1)
        for path in ("/", "/settings"):
            r = c.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertEqual(r.text.count(ELEMENT), 1, path)

    def test_an_administrator_sees_it_on_the_admin_page(self):
        r = signed_in_client(2, is_admin=True).get("/admin")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text.count(ELEMENT), 1)


if __name__ == "__main__":
    unittest.main()
