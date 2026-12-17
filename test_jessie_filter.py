import time
import unittest
from unittest import mock

import jessie_filter as jf


def email(title, ts, reactions=()):
    return {"ts": str(ts), "files": [{"title": title}],
            "reactions": [{"name": r} for r in reactions]}


def sec(ftype, title):
    return {"ts": "1", "text": "*Co* (1): <http://x> :e-mail:",
            "attachments": [{"text": f"Filing-Type: {ftype}\nTitle: {title}"}]}


class FakeSlack:
    def file_text(self, msg):
        return msg.get("_body", "")


SEC_MSGS = [
    sec("8-K", "Huntington Bancshares Incorporated Declares Cash Dividend On Its Series I Preferred Stock"),
    sec("8-K", "Fulton Financial Corporation Announces Increased Common Stock Dividend, Preferred Stock Dividend And $200 Million Repurchase Program"),
    sec("8-K", "Heico Corporation Reports Record Net Income (Up 33%) On Record Operating Income (Up 35%) And Record Net Sales (Up 21%) For The Fourth Quarter Of Fiscal 2026"),
    sec("6-K", "Capital Increase In Genmab As A Result Of Employee Warrant Exercise"),
    sec("10-Q", "Quarterly Report"),
]
TITLES = jf.sec_titles(SEC_MSGS)
NOW = time.time()


class Decide(unittest.TestCase):
    def d(self, title, age=30, reactions=(), body=""):
        m = email(title, NOW - age, reactions)
        m["_body"] = body
        return jf.decide(m, NOW, TITLES, FakeSlack())

    def test_only_8k_10q_are_reference_titles(self):
        self.assertNotIn("Capital Increase In Genmab As A Result Of Employee Warrant Exercise", TITLES)

    def test_8k_press_release_match_ticks(self):
        self.assertEqual(self.d("Huntington Bancshares Incorporated Declares Cash Dividend On Its Series I Preferred Stock"),
                         ("react", "white_check_mark"))

    def test_company_prefix_in_email_title_still_matches(self):
        t = ("Fulton Financial Corporation - Fulton Financial Corporation Announces Increased Common "
             "Stock Dividend, Preferred Stock Dividend and $200 Million Repurchase Program")
        self.assertEqual(self.d(t), ("react", "white_check_mark"))

    def test_13g_title(self):
        self.assertEqual(self.d("New Form SC 13G/A for Acme Corp"), ("react", "no_entry_sign"))

    def test_13g_in_alert_body(self):
        self.assertEqual(self.d("New SEC Document(s) for Acme", body="filed the following: SC 13G"),
                         ("react", "no_entry_sign"))

    def test_6k_alert_is_not_13g(self):
        self.assertEqual(self.d("New SEC Document(s) for CEMEX S.A.B de C.V", age=999, body="filed: 6-K")[0], "forward")

    def test_unmatched_waits_during_grace(self):
        self.assertEqual(self.d("Darling Ingredients Announces Mutual Decision", age=60)[0], "wait")

    def test_unmatched_forwards_after_grace(self):
        self.assertEqual(self.d("Next Elon Musk Opportunity... Hidden on Page 6 of the Bible?", age=900)[0], "forward")

    def test_already_actioned_is_skipped(self):
        self.assertEqual(self.d("Whitehaven Coal - ASX Alert", age=900, reactions=["no_entry_sign"])[0], "skip")

    def test_other_reactions_do_not_count_as_actioned(self):
        self.assertEqual(self.d("MPLX - Divestiture", age=900, reactions=["eyes"])[0], "forward")

    def test_late_sec_post_is_caught_within_grace(self):
        late = jf.sec_titles(SEC_MSGS + [sec("8-K", "Nordson Corporation Reports Record Fourth Quarter And Fiscal Year 2026 Results")])
        m = email("Nordson - Nordson Corporation Reports Record Fourth Quarter and Fiscal Year 2026 Results", NOW - 240)
        self.assertEqual(jf.decide(m, NOW, late, FakeSlack()), ("react", "white_check_mark"))

    def test_fuzzy_match_defers_to_claude(self):
        m = email("Heico Reports Record Net Income Up 33% for Fourth Quarter Fiscal 2026", NOW - 900)
        with mock.patch.object(jf, "ask_claude", return_value={"is_13g": False, "match": 0}) as c:
            self.assertEqual(jf.decide(m, NOW, TITLES, FakeSlack()), ("react", "white_check_mark"))
            self.assertTrue(c.called)

    def test_fuzzy_without_claude_forwards(self):
        m = email("Heico Reports Record Net Income Up 33% for Fourth Quarter Fiscal 2026", NOW - 900)
        with mock.patch.object(jf, "ask_claude", return_value=None):
            self.assertEqual(jf.decide(m, NOW, TITLES, FakeSlack())[0], "forward")

    def test_claude_not_called_for_clear_cases(self):
        with mock.patch.object(jf, "ask_claude") as c:
            self.d("Huntington Bancshares Incorporated Declares Cash Dividend On Its Series I Preferred Stock")
            self.d("Totally unrelated newsletter", age=900)
            self.assertFalse(c.called)


def sec_co(company, ftype, title, ts):
    return {"ts": str(ts), "text": f"*{company}* (1): <http://x> :e-mail:",
            "attachments": [{"text": f"Filing-Type: {ftype}\nTitle: {title}"}]}


class CompanyMatch(unittest.TestCase):
    def setUp(self):
        self.recs = jf.sec_records([
            sec_co("Worthington Industries", "8-K", "Worthington Enterprises Reports Second Quarter Fiscal 2027 Results", NOW - 600),
            sec_co("Trimble", "8-K", "Trimble Accelerates Growth With $2.2 Billion Sale Of Transportation & Logistics Segment", NOW - 600),
            sec_co("Canada Goose", "6-K", "Canada Goose Announces Commercial Leadership Succession", NOW - 600),
            sec_co("Bank Of Montreal", "8-K", "Something", NOW - 600),
            sec_co("Nordson", "8-K", "Nordson Corporation Reports Record Fourth Quarter", NOW - 90000),
        ])
        self.titles = jf.sec_titles([])

    def test_company_name_prefix_is_extracted(self):
        self.assertEqual(self.recs[0][0], "Worthington Industries")

    def test_only_8k_10q_records(self):
        self.assertNotIn("Canada Goose", [r[0] for r in self.recs])

    def test_exhibit_email_gets_company_candidate(self):
        c = jf.company_candidates("Worthington Enterprises - Q2 FY2027 Earnings Summary", NOW - 300, self.recs)
        self.assertEqual(len(c), 1)

    def test_different_wording_same_company(self):
        c = jf.company_candidates("Trimble Inc. - Trimble to Divest Transportation & Logistics Segment", NOW - 300, self.recs)
        self.assertEqual(len(c), 1)

    def test_old_filing_is_not_a_candidate(self):
        self.assertEqual(jf.company_candidates("Nordson - Results Presentation", NOW, self.recs), [])

    def test_generic_first_word_is_not_used(self):
        self.assertEqual(jf.company_candidates("Montreal bank news", NOW, self.recs), [])
        self.assertIsNone(jf.company_key("Bank Of Montreal"))

    def test_decide_uses_claude_for_company_candidate(self):
        m = email("Worthington Enterprises - Q2 FY2027 Earnings Summary", NOW - 900)
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "k"}), \
                mock.patch.object(jf, "ask_claude", return_value={"is_13g": False, "match": 0}) as c:
            r = jf.decide(m, NOW, [x[1] for x in self.recs], FakeSlack(), records=self.recs)
        self.assertEqual(r, ("react", "white_check_mark"))
        self.assertTrue(c.called)

    def test_decide_forwards_when_claude_says_no_match(self):
        m = email("Worthington Enterprises - Unrelated hiring news", NOW - 900)
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "k"}), \
                mock.patch.object(jf, "ask_claude", return_value={"is_13g": False, "match": None}):
            r = jf.decide(m, NOW, [x[1] for x in self.recs], FakeSlack(), records=self.recs)
        self.assertEqual(r[0], "forward")

    def test_canada_goose_6k_still_forwards(self):
        m = email("Canada Goose - Canada Goose Announces Commercial Leadership Succession", NOW - 900)
        with mock.patch.object(jf, "ask_claude") as c:
            r = jf.decide(m, NOW, [x[1] for x in self.recs], FakeSlack(), records=self.recs)
        self.assertEqual(r[0], "forward")
        self.assertFalse(c.called)


class NoKey(unittest.TestCase):
    def setUp(self):
        self.recs = jf.sec_records([
            sec_co("Worthington Industries", "8-K", "Worthington Enterprises Reports Second Quarter Fiscal 2027 Results", NOW - 600),
            sec_co("Liberty Global", "8-K", "Liberty Global Schedules Investor Call", NOW - 600),
            sec_co("Salesforce", "8-K", "Other Events", NOW - 600),
            sec_co("Canada Goose", "6-K", "x", NOW - 600),
        ])
        self.titles = [r[1] for r in self.recs]
        self.env = mock.patch.dict("os.environ", {}, clear=False)
        self.env.start()
        import os
        os.environ.pop("ANTHROPIC_API_KEY", None)

    def tearDown(self):
        self.env.stop()

    def d(self, title):
        return jf.decide(email(title, NOW - 900), NOW, self.titles, FakeSlack(), records=self.recs)

    def test_prefix_company_ticks(self):
        self.assertEqual(self.d("Worthington Enterprises - Q2 FY2027 Earnings Summary"), ("react", "white_check_mark"))

    def test_leading_words_without_separator_tick(self):
        self.assertEqual(self.d("Q4 2026 Liberty Global Ltd. Earnings Conference Call"), ("react", "white_check_mark"))

    def test_company_mentioned_late_in_title_forwards(self):
        self.assertEqual(self.d("Ten stocks to buy now including Worthington and others today")[0], "forward")

    def test_6k_company_forwards(self):
        self.assertEqual(self.d("Canada Goose - Canada Goose Announces Succession")[0], "forward")

    def test_toggle_off(self):
        with mock.patch.object(jf, "COMPANY_TICK_WITHOUT_LLM", False):
            self.assertEqual(self.d("Worthington Enterprises - Q2 FY2027 Earnings Summary")[0], "forward")


if __name__ == "__main__":
    unittest.main()
