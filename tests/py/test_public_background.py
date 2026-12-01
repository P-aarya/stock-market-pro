"""The stock-themed picture made for the old public price list: it is a safe, light image of its own and loads without a session. The start
page anyone sees at "/" before signing in now has a plain, clean background instead (and a centred name, features and plan cards)."""
import os
import re
import unittest
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

import _path  # noqa: F401
from _accounts import AccountsTestCase, signed_in_client
import api

STATIC = os.path.join(_path.ROOT, "static")
NAME, ROUTE = "bg-public.svg", "/bg-public.svg"
OTHERS = ("bg-login.svg", "bg-register.svg", "bg-settings.svg")


def read(*parts, binary=False):
    with open(os.path.join(*parts), "rb" if binary else "r", **({} if binary else {"encoding": "utf-8"})) as f:
        return f.read()


class ThePicture(unittest.TestCase):
    def test_it_is_a_valid_light_svg_that_fills_the_screen_whatever_its_shape(self):
        text = read(STATIC, NAME)
        root = ET.fromstring(text)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertIn("viewBox", root.attrib); self.assertEqual(root.attrib.get("preserveAspectRatio"), "xMidYMid slice")
        self.assertLess(len(text.encode("utf-8")), 60_000, "every signed-out visitor fetches it, so it should stay light")

    def test_it_is_a_picture_only_no_scripts_no_links_no_outside_files_no_text(self):
        text = read(STATIC, NAME)
        for forbidden in ("<script", "onload", "onclick", "<foreignObject", "<a ", "xlink:href", "href=", "http://www.w3.org/1999/xlink", "@import", "<image", "<style", "<text"):
            self.assertNotIn(forbidden, text, forbidden)
        self.assertEqual(re.findall(r"https?://[^\"' )]+", text), ["http://www.w3.org/2000/svg"])             # only the SVG namespace

    def test_it_is_its_own_picture_not_a_copy_of_any_other_page_s(self):
        mine = read(STATIC, NAME)
        for other in OTHERS:
            self.assertNotEqual(mine, read(STATIC, other), other)

    def test_it_is_a_dark_picture_that_does_not_fight_the_text(self):
        text = read(STATIC, NAME)
        self.assertIn('fill="#050508"', text)                               # the app's own page colour underneath
        self.assertIn('id="vig"', text)                                     # a vignette darkens the edges

    def test_it_has_the_market_board_pieces_a_heat_map_of_up_and_down_tiles_sparklines_and_a_ticker_tape(self):
        text = read(STATIC, NAME)
        self.assertIn("#00e676", text); self.assertIn("#ff4444", text)       # up and down, in the app's own green and red
        self.assertGreaterEqual(text.count("<rect"), 40)                    # tiles, sparkline cards and tape bars


class HowItIsServed(AccountsTestCase, unittest.TestCase):
    def test_it_loads_before_anyone_signs_in_as_a_cacheable_image(self):
        c = TestClient(api.app, follow_redirects=False)
        r = c.get(ROUTE)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/svg+xml")
        self.assertIn("max-age=", r.headers["cache-control"]); self.assertIn("public", r.headers["cache-control"])
        self.assertEqual(r.content, read(STATIC, NAME, binary=True))
        self.assertIn(ROUTE, api._APP_ASSETS); self.assertIn(ROUTE, api._OPEN_PATHS)

    def test_the_picture_route_does_not_open_up_the_rest_of_the_folder_or_the_account_pages(self):
        c = TestClient(api.app, follow_redirects=False)
        for path in ("/static/bg-public.svg", "/bg-public.svg/../make_icons.py", "/bg-other.svg", "/bg-public.svgx"):
            self.assertNotEqual(c.get(path).status_code, 200, path)
        self.assertEqual(c.get("/api/profile").status_code, 401)           # being able to fetch the picture opens nothing else
        self.assertEqual(c.get("/settings").status_code, 302)

    def test_the_start_page_has_a_plain_background_and_fills_in_the_plans(self):
        r = TestClient(api.app, follow_redirects=False).get("/")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("bg-public", r.text)
        self.assertNotIn("<!--PLAN", r.text)
        self.assertIn("no-cache", r.headers["cache-control"])

    def test_the_dashboard_a_signed_in_person_gets_at_the_same_address_does_not_use_it(self):
        page = signed_in_client(1, tier=1).get("/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("bg-public", page.text)


class TheStartPage(unittest.TestCase):
    css = read(_path.ROOT, "public.html").split("</style>")[0]
    page = read(_path.ROOT, "public.html")

    def rule(self, selector):
        found = re.search(r"(?:^|\n)" + re.escape(selector) + r"\{([^}]*)\}", self.css)
        self.assertIsNotNone(found, selector)
        return found.group(1)

    def test_the_background_is_plain(self):
        self.assertNotIn("url(", self.css)
        self.assertNotIn("body::before", self.css)                                # no picture layer behind the page
        self.assertIn("background:var(--bg)", self.rule("body"))

    def test_the_name_is_big_and_by_ayeim_ventures_is_centred_under_it(self):
        self.assertIn('<div class="name"><h1>Aymetrix</h1><small>by AYEIM Ventures</small></div>', self.page)
        self.assertIn("align-items:center", self.rule(".name"))                  # the small line is centred under the word, not the logo too
        self.assertIn("font-size:60px", self.rule(".name h1"))

    def test_features_three_a_row_and_plans_six_a_row_on_a_computer(self):
        self.assertIn("grid-template-columns:repeat(3,minmax(0,1fr))", self.rule(".feat"))
        self.assertIn("grid-template-columns:repeat(6,minmax(0,1fr))", self.rule(".plans"))

    def test_sign_in_and_create_account_are_top_right(self):
        bar = re.search(r'<header class="bar">(.*?)</header>', self.page, re.S).group(1)
        self.assertEqual(re.findall(r'href="([^"]+)"', bar), ["/login", "/register"])
        self.assertIn("justify-content:flex-end", self.rule(".bar"))

    def test_nothing_is_fixed_in_place(self):
        self.assertNotIn("position:fixed", self.css)


if __name__ == "__main__":
    unittest.main()
