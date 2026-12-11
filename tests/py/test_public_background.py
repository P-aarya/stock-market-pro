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

    def test_the_background_is_plain_with_a_soft_glow_behind_the_name(self):
        body = self.rule("body")
        self.assertNotIn("url(", body)                                            # no picture, only the dark colour and one glow
        self.assertNotIn("body::before", self.css)                                # no picture layer behind the page
        self.assertIn("radial-gradient(", body)
        self.assertTrue(body.split("background:")[1].split(";")[0].endswith(",var(--bg)"))

    def test_the_name_is_solid_silver_in_montserrat_and_the_by_line_is_white(self):
        h1 = self.rule(".name h1")
        self.assertIn('font-family:"Montserrat"', h1)
        self.assertIn("color:#d4dbe6", h1)
        self.assertNotIn("gradient", h1); self.assertNotIn("shadow", h1)         # a plain colour, no shadow or fade
        self.assertIn("color:#fff", self.rule(".name small"))
        self.assertIn("src:url(/fonts/montserrat-800.woff2)", self.css)
        self.assertIn("/fonts/montserrat-800.woff2", api._APP_ASSETS)            # served, and opens before signing in
        self.assertIn("/fonts/montserrat-800.woff2", api._OPEN_PATHS)
        self.assertTrue(os.path.exists(os.path.join(_path.ROOT, "static", "montserrat-800.woff2")))

    def test_card_titles_are_light_blue_and_box_headings_white(self):
        self.assertIn("--title:#93c5fd", self.rule(":root"))
        self.assertIn("color:var(--title)", self.rule(".feat b"))
        self.assertIn("color:var(--title)", self.rule(".plans .pn"))
        self.assertIn("color:#fff", self.rule(".get h2"))
        self.assertIn("color:#fff", self.rule(".plans-h h2"))

    def test_the_tagline_and_no_start_button_menu_or_contact_lines(self):
        self.assertIn('<p class="tag">Your markets, your portfolio, one place.</p>', self.page)
        for gone in ("Start exploring", "Start Exploring", "contact@", "www.", "BUILDING A SMARTER", "<nav"):
            self.assertNotIn(gone, self.page)

    def test_what_you_get_has_five_lines_with_your_portfolio_and_the_ai_assistant(self):
        feat = re.search(r'<ul class="feat">(.*?)</ul>', self.page, re.S).group(1)
        self.assertEqual(re.findall(r"<b>(.*?)</b>", feat),
                         ["Live prices &amp; charts", "AI price predictions", "Your portfolio", "Market news", "AI assistant"])

    def test_the_laptop_shows_a_real_dashboard_screenshot(self):
        self.assertIn('src="/intro-dashboard.webp"', self.page)
        self.assertIn("/intro-dashboard.webp", api._OPEN_PATHS)                  # loads before signing in
        self.assertTrue(os.path.exists(os.path.join(_path.ROOT, "static", "intro-dashboard.webp")))

    def test_it_fits_one_laptop_screen(self):
        self.assertIn("min-height:100vh", self.rule(".wrap"))
        self.assertIn("@media(max-height:820px) and (min-width:1101px)", self.css)

    def test_the_introduction(self):
        self.assertIn("Explore every sector, keep up with news on your stocks and global markets, and follow upcoming IPOs "
                      "and digital assets, all without switching between apps.", self.page)

    def test_the_name_is_big_and_by_ayeim_ventures_is_centred_under_it(self):
        self.assertIn('<div class="name"><h1>Aymetrix</h1><small>by AYEIM Ventures</small></div>', self.page)
        self.assertIn("align-items:center", self.rule(".name"))                  # the small line is centred under the word, not the logo too
        self.assertIn("font-size:60px", self.rule(".name h1"))

    def test_laptop_name_and_box_in_a_row_and_plans_six_a_row_on_a_computer(self):
        self.assertEqual(self.rule(".top").count("minmax("), 3)
        self.assertIn("grid-template-columns:repeat(6,minmax(0,1fr))", self.rule(".plans"))

    def test_sign_in_and_create_account_are_top_right(self):
        bar = re.search(r'<header class="bar">(.*?)</header>', self.page, re.S).group(1)
        self.assertEqual(re.findall(r'href="([^"]+)"', bar), ["/login", "/register"])
        self.assertIn("justify-content:flex-end", self.rule(".bar"))

    def test_nothing_is_fixed_in_place_except_the_copyright_line_and_the_contact_bubble(self):
        fixed = re.findall(r"([^{}\n]+)\{[^}]*position:fixed", self.css)
        self.assertEqual([s.strip() for s in fixed], [".contact", ".copyright"])
        self.assertGreater(self.page.index('<footer class="copyright"'), self.page.index("</main>"))     # outside the page's own content
        self.assertGreater(self.page.index('<details class="contact"'), self.page.index("</main>"))

    def test_the_contact_bubble_opens_the_email_address(self):
        self.assertIn('<summary aria-label="Contact us">', self.page)
        self.assertIn('<a href="mailto:info@ayeim.com">info@ayeim.com</a>', self.page)


if __name__ == "__main__":
    unittest.main()
