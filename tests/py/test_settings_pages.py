"""The FAQ and About us pages in Settings: every account gets them (the Free plan included), every sidebar button has its section and its
address (/settings#faq, /settings#about), the questions are all answered, the links inside them go somewhere real, and what they say about
plans agrees with tiers.py. No database."""
import re
import unittest

from fastapi.testclient import TestClient

import _path  # noqa: F401
from _accounts import AccountsTestCase, signed_in_client
import api
import tiers

PAGE = open(f"{_path.ROOT}/settings.html", encoding="utf-8").read()
BUTTONS = re.findall(r'<button class="sec-btn"[^>]*data-sec="(\w+)"', PAGE)
SECTIONS = re.findall(r'<section class="section" id="sec-(\w+)"', PAGE)


def section(name):
    return PAGE.split(f'id="sec-{name}"')[1].split("</section>")[0]


class TheSidebar(unittest.TestCase):
    def test_faq_and_about_us_are_the_last_two_buttons_and_every_button_has_its_section(self):
        self.assertEqual(BUTTONS, ["account", "notifications", "security", "help", "requests", "invite", "data", "faq", "about"])
        self.assertEqual(SECTIONS, BUTTONS)
        for name, label in (("faq", "FAQ"), ("about", "About us")):
            self.assertRegex(PAGE, rf'data-sec="{name}" role="tab"><svg[^>]*>.*?</svg>{label}</button>')

    def test_the_address_of_each_section_is_known_to_the_page(self):
        known = re.search(r"\[((?:'\w+',? ?)+)\]\.includes\(h\)", PAGE).group(1)
        self.assertEqual(re.findall(r"'(\w+)'", known), BUTTONS)

    def test_the_page_does_not_scroll_sideways_on_a_phone_because_the_strip_scrolls_instead(self):
        self.assertRegex(PAGE, r"\.side\{position:static;flex-direction:row;[^}]*overflow-x:auto")


class TheFaq(unittest.TestCase):
    faq = section("faq")

    def test_there_are_questions_in_three_groups_each_with_a_real_answer(self):
        self.assertEqual(re.findall(r"<h2>([^<]+)</h2>", self.faq), ["Frequently asked questions", "About Aymetrix and its data", "Your account", "Plans and help"])
        items = re.findall(r"<details><summary>(.*?)</summary><div class=\"ans\">(.*?)</div></details>", self.faq, re.S)
        self.assertGreaterEqual(len(items), 15)
        self.assertEqual(len(items), self.faq.count("<details>"))                                 # none is malformed
        questions = [q for q, _ in items]
        self.assertEqual(len(set(questions)), len(questions))
        for question, answer in items:
            self.assertTrue(question.endswith("?"), question)
            self.assertGreater(len(re.sub(r"<[^>]+>", "", answer).strip()), 20, question)

    def test_it_answers_the_questions_people_ask_before_they_trust_a_finance_app(self):
        text = re.sub(r"<[^>]+>", " ", self.faq)
        for needle in ("information purposes only", "US stock market only", "Yahoo Finance", "Securities and Exchange Commission", "FRED",
                       "once a minute", "every night", "Only you and our administrators", "30 days", "Profile and plan"):
            self.assertIn(needle, text, needle)

    def test_the_plan_it_names_for_the_help_desk_is_the_one_tiers_py_says(self):
        plan = tiers.upgrade_info("raise_ticket")["required_name"]
        self.assertEqual(plan, "Basic")
        self.assertIn(f"Raising tickets comes with the {plan} plan and up.", self.faq)

    def test_every_link_in_it_goes_to_a_section_that_exists(self):
        targets = re.findall(r'href="#(\w+)"', self.faq)
        self.assertGreaterEqual(len(targets), 5)
        for target in targets:
            self.assertIn(target, SECTIONS, target)

    def test_a_question_opens_from_the_keyboard_without_a_script(self):
        self.assertIn(".faq summary:focus-visible", PAGE)
        self.assertNotRegex(self.faq, r"<script|onclick=")


class TheAboutPage(unittest.TestCase):
    about = section("about")

    def test_it_says_who_makes_aymetrix_and_what_is_inside(self):
        text = re.sub(r"<[^>]+>", " ", self.about)
        self.assertIn("AYEIM Ventures", text)
        for tab in ("Home", "Market", "IPOs", "Watchlist", "Commodities", "Learn", "News", "Portfolio and Transactions", "Bounty"):
            self.assertIn(tab, text, tab)
        self.assertIn("not financial advice", text)

    def test_get_in_touch_opens_the_help_desk_and_names_the_plan_that_has_it(self):
        self.assertIn('href="#help"', self.about)
        self.assertIn(f"comes with the {tiers.upgrade_info('raise_ticket')['required_name']} plan and up.", self.about)

    def test_nothing_unfinished_is_left_in_either_page(self):
        for part in (section("faq"), self.about):
            for word in ("TODO", "lorem", "FIXME", "[your", "xxx", "TBD"):
                self.assertNotIn(word, part, word)


class ServedToEveryAccount(AccountsTestCase, unittest.TestCase):
    def test_every_plan_gets_both_pages_and_a_visitor_gets_neither(self):
        for level in range(1, 7):
            r = signed_in_client(10 + level, tier=level).get("/settings")
            self.assertEqual(r.status_code, 200, level)
            self.assertIn('id="sec-faq"', r.text); self.assertIn('id="sec-about"', r.text)
        r = TestClient(api.app, follow_redirects=False).get("/settings")
        self.assertIn(r.status_code, (302, 401))
        self.assertNotIn("sec-faq", r.text)

    def test_the_pages_need_no_data_from_the_server(self):
        self.assertEqual(tiers.feature_for("GET", "/settings"), tiers.NO_FEATURE)               # nothing here is part of any plan


if __name__ == "__main__":
    unittest.main()
