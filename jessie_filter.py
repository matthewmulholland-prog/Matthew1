#!/usr/bin/env python3
"""Jessie email filter.

Polls #jessie and, for every new email message:
  * 13G filing                                   -> react :no_entry_sign:
  * 8-K / 10-Q already posted in #news-publisher-sec -> react :white_check_mark:
  * anything else (after a grace period)         -> forward a link to #jessie-2

Rules are deterministic. Claude (Haiku) is only called for the leftovers where a
title is a *near* match to an SEC post, so most runs cost zero tokens.

Env vars:
  SLACK_BOT_TOKEN     required  (scopes: channels:history, channels:read, chat:write,
                                 reactions:write, files:read; bot must be in all 3 channels)
  ANTHROPIC_API_KEY   optional  (without it, same-company 8-K/10-Q emails are ticked by a
                                 stricter rule and other fuzzy cases are forwarded)

Usage:
  python3 jessie_filter.py --once              # one pass (cron / scheduler)
  python3 jessie_filter.py --loop              # every 120s until 23:30 UTC
  python3 jessie_filter.py --once --dry-run    # log decisions, change nothing
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

JESSIE = "C8QPUF8CA"
SEC = "C01DS0NAR6E"
JESSIE_2 = "C0CT4BT45HC"

GRACE_SECONDS = 5 * 60      # wait this long for the SEC post before giving up
LOOP_INTERVAL = 120
WINDOW_START = dt.time(20, 30)
WINDOW_END = dt.time(23, 30)
STATE_FILE = os.environ.get("JESSIE_STATE", "jessie_state.json")
CLAUDE_MODEL = "claude-haiku-5-5"
# With no API key, tick an email when the same company (named at the start of the title)
# has an 8-K/10-Q post within an hour. Set JESSIE_COMPANY_TICK=0 to turn this off.
COMPANY_TICK_WITHOUT_LLM = os.environ.get("JESSIE_COMPANY_TICK", "1") != "0"

ACTIONED = {"white_check_mark", "no_entry_sign"}
RE_13G = re.compile(r"\b(?:SC\s*)?13G(?:/A)?\b", re.I)


# --------------------------------------------------------------------------- #
# Pure logic (unit-tested)
# --------------------------------------------------------------------------- #
def norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (s or "").lower())).strip()


def tokens(s):
    return set(norm(s).split())


def jaccard(a, b):
    a, b = tokens(a), tokens(b)
    return len(a & b) / len(a | b) if a and b else 0.0


def email_title(msg):
    files = msg.get("files") or []
    if files:
        return files[0].get("title") or files[0].get("name") or ""
    return msg.get("text") or ""


def has_action_reaction(msg):
    return any(r.get("name") in ACTIONED for r in msg.get("reactions", []))


def message_blob(msg):
    """All text of a bot post, including attachments."""
    parts = [msg.get("text") or ""]
    for a in msg.get("attachments") or []:
        for k in ("title", "text", "fallback", "pretext"):
            parts.append(a.get(k) or "")
        for f in a.get("fields") or []:
            parts.append(f"{f.get('title', '')}: {f.get('value', '')}")
    return "\n".join(p for p in parts if p)


def parse_sec_post(msg):
    """Return (filing_type, title) from a #news-publisher-sec post, or None."""
    blob = message_blob(msg)
    ft = re.search(r"Filing-Type:\s*([^\s]+)", blob)
    ti = re.search(r"Title:\s*(.+)", blob)
    if not (ft and ti):
        return None
    return ft.group(1).strip(), ti.group(1).strip()


def sec_titles(sec_msgs):
    out = []
    for m in sec_msgs:
        p = parse_sec_post(m)
        if p and p[0].upper() in ("8-K", "10-Q"):
            out.append(p[1])
    return out


GENERIC_FIRST = {"first", "general", "american", "united", "national", "bank", "banco", "global",
                 "international", "republic", "western", "southern", "northern", "public", "great",
                 "home", "capital", "energy", "financial", "citizens", "new", "north", "south"}
SUFFIXES = {"inc", "corp", "corporation", "company", "co", "ltd", "plc", "llc", "lp", "group",
            "holdings", "the", "trust"}
COMPANY_WINDOW = 3600  # seconds either side of the email


def company_key(name):
    toks = [t for t in norm(name).split() if t not in SUFFIXES]
    if toks and len(toks[0]) >= 4 and toks[0] not in GENERIC_FIRST:
        return toks[0]
    return None


def sec_records(sec_msgs):
    """(company, title, ts) for each 8-K/10-Q post in #news-publisher-sec."""
    out = []
    for m in sec_msgs:
        p = parse_sec_post(m)
        if not p or p[0].upper() not in ("8-K", "10-Q"):
            continue
        c = re.match(r"\s*\*(.+?)\*", m.get("text") or "")
        out.append((c.group(1) if c else "", p[1], float(m["ts"])))
    return out


def lead_tokens(title):
    """Tokens of the 'Company - Headline' prefix, or the first 5 words if there is no separator."""
    prefix = re.split(r"\s+[-|:]\s+", title or "", maxsplit=1)[0]
    toks = norm(prefix).split()
    return set(toks) if prefix != title else set(toks[:5])


def company_candidates(title, email_ts, records, strict=False):
    toks = lead_tokens(title) if strict else tokens(title)
    out = []
    for company, t, ts in records:
        k = company_key(company)
        if k and k in toks and abs(ts - email_ts) <= COMPANY_WINDOW and t not in out:
            out.append(t)
    return out


def exact_match(title, titles):
    t = norm(title)
    if not t:
        return None
    for s in titles:
        n = norm(s)
        if len(n) >= 15 and (n in t or t in n):
            return s
    return None


def fuzzy_candidates(title, titles, threshold=0.5):
    return [s for s in titles if jaccard(title, s) >= threshold]


# --------------------------------------------------------------------------- #
# Slack / Claude I/O
# --------------------------------------------------------------------------- #
class Slack:
    def __init__(self, token, dry_run=False):
        self.token, self.dry_run = token, dry_run

    def call(self, method, params=None, post=False):
        url = f"https://slack.com/api/{method}"
        data = None
        headers = {"Authorization": f"Bearer {self.token}"}
        if post:
            data = json.dumps(params or {}).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"
        elif params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    body = json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(int(e.headers.get("Retry-After", "5")))
                    continue
                raise
            if not body.get("ok"):
                if body.get("error") == "already_reacted":
                    return body
                raise RuntimeError(f"{method}: {body.get('error')}")
            return body
        raise RuntimeError(f"{method}: rate limited")

    def history(self, channel, oldest):
        out, cursor = [], None
        self.pages = 0
        while True:
            self.pages += 1
            p = {"channel": channel, "oldest": f"{oldest:.6f}", "limit": 200}
            if cursor:
                p["cursor"] = cursor
            b = self.call("conversations.history", p)
            out += b.get("messages", [])
            cursor = (b.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                self.last_pages = self.pages
                return out

    def react(self, ts, emoji):
        if self.dry_run:
            return
        self.call("reactions.add", {"channel": JESSIE, "timestamp": ts, "name": emoji}, post=True)

    def forward(self, ts, title):
        if self.dry_run:
            return
        link = self.call("chat.getPermalink", {"channel": JESSIE, "message_ts": ts})["permalink"]
        self.call("chat.postMessage", {
            "channel": JESSIE_2,
            "text": f":incoming_envelope: <{link}|{title or '(untitled email)'}>",
            "unfurl_links": False, "unfurl_media": False,
        }, post=True)

    def file_text(self, msg):
        files = msg.get("files") or []
        if not files:
            return ""
        url = files[0].get("url_private")
        if not url:
            return ""
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read(200_000).decode("utf-8", "replace")


def ask_claude(title, candidates):
    """Return {'is_13g': bool, 'match': int|None}. None if Claude is unavailable."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        if not getattr(ask_claude, "warned", False):
            log("WARNING: ANTHROPIC_API_KEY is not set; near-match emails will be forwarded without a Claude check")
            ask_claude.warned = True
        return None
    prompt = (
        "An email arrived with this subject:\n"
        f"{title}\n\n"
        "Candidate SEC filings (8-K/10-Q) already published for the same company or with similar titles:\n"
        + "\n".join(f"{i}: {c}" for i, c in enumerate(candidates))
        + "\n\nReply with JSON only: {\"is_13g\": <true if the email is about a "
        "Schedule 13G filing>, \"match\": <index of the candidate that is the same "
        "announcement as the email (a press release, exhibit, presentation, earnings call notice or summary of the same event counts), or null if none clearly is>}."
    )
    body = json.dumps({"model": CLAUDE_MODEL, "max_tokens": 60,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            text = json.load(r)["content"][0]["text"]
        return json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    except Exception as e:  # never let an LLM hiccup break the run
        log(f"claude unavailable ({e}); falling back to forward")
        return None


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def log(msg):
    print(f"{dt.datetime.now(dt.timezone.utc):%H:%M:%S}Z {msg}", flush=True)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"done": {}}


def save_state(state, now):
    state["done"] = {k: v for k, v in state["done"].items() if now - float(k) < 86400}
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def decide(msg, now, titles, slack, ignore_reactions=False, records=None):
    """Return ('react', emoji) | ('forward', None) | ('wait', None) | ('skip', None)."""
    if has_action_reaction(msg) and not ignore_reactions:
        return "skip", None
    title = email_title(msg)
    body = title
    if re.match(r"New SEC Document", title, re.I):   # form type only in the body
        try:
            body += " " + slack.file_text(msg)
        except Exception as e:
            log(f"could not read file for '{title}': {e}")
    if RE_13G.search(body):
        return "react", "no_entry_sign"
    if exact_match(title, titles):
        return "react", "white_check_mark"
    age = now - float(msg["ts"])
    if age < GRACE_SECONDS:
        return "wait", None
    if (not os.environ.get("ANTHROPIC_API_KEY") and COMPANY_TICK_WITHOUT_LLM
            and company_candidates(title, float(msg["ts"]), records or [], strict=True)):
        return "react", "white_check_mark"
    cands = fuzzy_candidates(title, titles)
    for c in company_candidates(title, float(msg["ts"]), records or []):
        if c not in cands:
            cands.append(c)
    if cands:
        verdict = ask_claude(title, cands)
        if verdict:
            if verdict.get("is_13g"):
                return "react", "no_entry_sign"
            m = verdict.get("match")
            if isinstance(m, int) and 0 <= m < len(cands):
                return "react", "white_check_mark"
    return "forward", None


def run_once(slack, lookback_min=None, audit=False, args_only_misses=True):
    now = time.time()
    state = load_state()
    first_run = not state["done"]
    oldest = now - (120 if first_run else GRACE_SECONDS + 300)
    if lookback_min:
        oldest = now - lookback_min * 60
    jessie_msgs = [m for m in slack.history(JESSIE, oldest) if "thread_ts" not in m
                   or m.get("thread_ts") == m.get("ts")]
    sec_msgs = slack.history(SEC, oldest - 600)
    sec_pages = getattr(slack, 'last_pages', '?')
    titles = sec_titles(sec_msgs)
    records = sec_records(sec_msgs)
    counts = {"react": 0, "forward": 0, "wait": 0, "skip": 0}
    if audit:
        log(f"SEC posts read: {len(sec_msgs)} in {sec_pages} page(s), 8-K/10-Q titles parsed: {len(titles)}")
        if sec_msgs:
            tss = sorted(float(m['ts']) for m in sec_msgs)
            f = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime('%m-%d %H:%MZ')
            log(f"SEC range: {f(tss[0])} .. {f(tss[-1])}")
        if jessie_msgs:
            tss = sorted(float(m['ts']) for m in jessie_msgs)
            log(f"jessie range: {f(tss[0])} .. {f(tss[-1])}, {len(jessie_msgs)} msgs")
        parsed_all = [(m, parse_sec_post(m)) for m in sec_msgs]
        if sec_msgs and not titles:
            log("no titles parsed; raw sample of one SEC post follows:")
            print(json.dumps(sec_msgs[0], indent=2)[:3000])
        for t in titles:
            log(f"SEC title: {t[:90]!r}")
        for msg in sorted(jessie_msgs, key=lambda m: float(m["ts"])):
            action, emoji = decide(msg, now, titles, slack, ignore_reactions=True, records=records)
            have = [r["name"] for r in msg.get("reactions", [])]
            if "white_check_mark" in have and emoji != "white_check_mark":
                t = email_title(msg)
                best = max(titles, key=lambda s: jaccard(t, s), default="")
                log(f"MISS {t[:70]!r} best={best[:60]!r} score={jaccard(t, best):.2f}")
                key = re.split(r"\s+-\s+|:", t)[0].split()
                key = key[0].lower() if key and len(key[0]) >= 4 else ""
                hits = [p for _, p in parsed_all if p and key and key in message_blob(_).lower()]
                hits += [("raw", message_blob(_)[:90]) for _, p in parsed_all if not p and key and key in message_blob(_).lower()]
                for h in hits[:2]:
                    log(f"     SEC has: {h[0]} | {h[1][:80]}")
            elif not args_only_misses:
                log(f"{email_title(msg)[:70]!r} existing={have} script={emoji or action}")
        return
    for msg in sorted(jessie_msgs, key=lambda m: float(m["ts"])):
        ts = msg["ts"]
        if ts in state["done"]:
            continue
        action, emoji = decide(msg, now, titles, slack, records=records)
        counts[action] += 1
        title = email_title(msg)
        if action == "react":
            log(f":{emoji}: {title!r}")
            slack.react(ts, emoji)
        elif action == "forward":
            log(f"forward -> #jessie-2: {title!r}")
            slack.forward(ts, title)
        elif action == "skip":
            pass
        else:
            continue
        if not slack.dry_run:
            state["done"][ts] = int(now)
            save_state(state, now)
    log(f"pass done: {counts}")


def in_window(now=None):
    t = (now or dt.datetime.now(dt.timezone.utc)).time()
    return WINDOW_START <= t < WINDOW_END


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--lookback", type=int, metavar="MIN", help="read this many minutes back (testing)")
    ap.add_argument("--audit", action="store_true", help="compare decisions with existing reactions; changes nothing")
    ap.add_argument("--ignore-window", action="store_true", help="skip the 20:30-23:30 UTC guard")
    a = ap.parse_args()
    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        sys.exit("SLACK_BOT_TOKEN is not set")
    slack = Slack(token, a.dry_run or a.audit)
    while True:
        if a.ignore_window or in_window():
            try:
                run_once(slack, a.lookback, a.audit)
            except Exception as e:
                log(f"pass failed: {e}")
        elif a.loop:
            log("outside 20:30-23:30 UTC window; stopping")
            return
        else:
            log("outside 20:30-23:30 UTC window; nothing to do")
        if a.once:
            return
        time.sleep(LOOP_INTERVAL)


if __name__ == "__main__":
    main()
