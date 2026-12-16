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


if __name__ == "__main__":
    unittest.main()
