#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check-gehackt.py - read the Tweakers news feed (RSS), pick the articles that
contain a keyword ("gehackt"), show them as a table (text / HTML for e-mail /
JSON) and flag which items are NEW since the previous run.

Default source is https://tweakers.net/feeds/nieuws.xml (--source rss). The
feed only holds the most recent articles, so run it regularly (e.g. from
cron). --source search uses the tweakers.net search page instead; that one
sits behind the DPG consent gate and needs --cookie / TWEAKERS_COOKIE.

Only the Python standard library is used (works on Python 3.6+, so RHEL 8/9,
Debian 10+, Ubuntu 18.04+ out of the box).

Table columns:  Item | Gehackt | When | New/Old
  Item     the company/organisation that was hacked (guessed from the headline)
  Gehackt  the article headline (a link in the HTML output)
  When     time of the article as shown by Tweakers (wall-clock, site time)
  New/Old  NEW if the article URL was not seen on an earlier run, else old

State (matching articles of the last 14 days, so the table also shows ones that
already dropped out of the feed) is kept in a small JSON file, by default
~/.local/state/tweakers-gehackt/seen.json

Examples
  ./check-gehackt.py                         # text table to the terminal
  ./check-gehackt.py --format html > out.html
  ./check-gehackt.py --json-file export.json --html-file mail.html
  ./check-gehackt.py --only-new --email-to me@example.com   # cron friendly
  ./check-gehackt.py --from-file saved_page.html --no-save   # offline test

Exit codes: 0 ok, 2 download failed, 3 no article links found on the page
(layout changed or request blocked - see --debug / --from-file).
"""

import argparse
import gzip
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.mime.text import MIMEText
from email.utils import parsedate_tz
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlparse
from http.cookiejar import LWPCookieJar
from urllib.request import HTTPCookieProcessor, Request, build_opener

SEARCH_URL = "https://tweakers.net/zoeken/"
RSS_URL = "https://tweakers.net/feeds/nieuws.xml"
DEFAULT_UA = "tweakers-gehackt-check/1.0 (personal script)"

# Words that end the "who was hacked" phrase when walking backwards from "gehackt"
STOP = set(
    "is zijn wordt worden na door van bij en hebben heeft had weer opnieuw ook "
    "nog alweer mogelijk deels volledig de het een dat die dit om voor met op "
    "in uit aan als naar over tegen hackers hacker onbekende nu ik je jij u we wij".split()
)

MONTHS = {
    "jan": 1, "feb": 2, "mrt": 3, "maa": 3, "apr": 4, "mei": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "okt": 10, "nov": 11, "dec": 12,
}


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

def fetch(opener, url, user_agent, data=None, cookie=None, timeout=20):
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "nl,en;q=0.8",
        "Accept-Encoding": "gzip",
    }
    if cookie:
        headers["Cookie"] = cookie
    req = Request(url, data=data, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read()
        if resp.headers.get("Content-Encoding", "").lower() == "gzip":
            data = gzip.decompress(data)
        charset = resp.headers.get_content_charset() or "utf-8"
        final_url = resp.geturl()
    return data.decode(charset, errors="replace"), final_url


class ConsentFinder(HTMLParser):
    """Finds an 'accept' button (in a <form>) or link on a consent page."""
    ACCEPT = re.compile(r"akkoord|accepteer|alles toestaan|agree|accept", re.I)
    REJECT = re.compile(r"weiger|niet |reject|decline|instelling|settings|beheer", re.I)

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.forms, self.links = [], []
        self._form = self._btn = self._link = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._form = {"action": a.get("action") or "",
                          "method": (a.get("method") or "get").lower(),
                          "fields": [], "buttons": []}
            self.forms.append(self._form)
        elif tag == "input" and self._form is not None:
            kind = (a.get("type") or "text").lower()
            if kind == "hidden" and a.get("name"):
                self._form["fields"].append((a["name"], a.get("value") or ""))
            elif kind in ("submit", "button"):
                self._form["buttons"].append(
                    [a.get("name"), a.get("value") or "", a.get("value") or ""])
        elif tag == "button" and self._form is not None:
            self._btn = [a.get("name"), a.get("value") or "", ""]
            self._form["buttons"].append(self._btn)
        elif tag == "a" and a.get("href"):
            self._link = [a["href"], ""]
            self.links.append(self._link)

    def handle_data(self, data):
        if self._btn is not None:
            self._btn[2] += data
        if self._link is not None:
            self._link[1] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "button":
            self._btn = None
        elif tag == "a":
            self._link = None


def accept_consent(opener, page_url, body, user_agent, cookie):
    """Best effort: press the 'akkoord' button/link. Returns a description or None."""
    finder = ConsentFinder()
    finder.feed(body)
    finder.close()

    def wanted(text):
        text = clean(text)
        return bool(ConsentFinder.ACCEPT.search(text)) and not ConsentFinder.REJECT.search(text)

    for form in finder.forms:
        for name, value, text in form["buttons"]:
            if not wanted(text):
                continue
            fields = list(form["fields"]) + ([(name, value)] if name else [])
            target = urljoin(page_url, form["action"])
            if form["method"] == "post":
                fetch(opener, target, user_agent, data=urlencode(fields).encode("utf-8"),
                      cookie=cookie)
            else:
                sep = "&" if "?" in target else "?"
                fetch(opener, target + sep + urlencode(fields), user_agent, cookie=cookie)
            return "form " + target
    for href, text in finder.links:
        if wanted(text):
            target = urljoin(page_url, href)
            fetch(opener, target, user_agent, cookie=cookie)
            return "link " + target
    return None


def has_articles(url, body, types):
    parser = ResultParser(url, types)
    parser.feed(body)
    parser.close()
    return any(ev[0] == "link" for ev in parser.events)


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def parse_feed_date(text):
    """RSS (RFC 822) or Atom (ISO) date -> naive wall-clock datetime as written."""
    text = (text or "").strip()
    if re.match(r"\d{4}-\d{2}-\d{2}", text):
        return parse_iso(text)
    tup = parsedate_tz(text)
    if tup:
        try:
            return datetime(*tup[:6])
        except ValueError:
            return None
    return None


def parse_feed(xml_text):
    """Return [{"url","title","when","text"}] from an RSS 2.0 or Atom feed."""
    xml_text = re.sub(r"^\s*<\?xml[^>]*\?>", "", xml_text)
    root = ET.fromstring(xml_text)
    entries = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        d = {"title": "", "url": "", "when": None, "text": ""}
        for ch in el:
            name = _local(ch.tag)
            if name == "title":
                d["title"] = clean(html.unescape(ch.text or ""))
            elif name == "link" and not d["url"]:
                d["url"] = (ch.get("href") or clean(ch.text)).strip()
            elif name in ("pubDate", "published", "updated", "date") and d["when"] is None:
                d["when"] = parse_feed_date(ch.text)
            elif name in ("description", "summary", "content", "encoded"):
                d["text"] += " " + clean(re.sub(r"<[^>]+>", " ", html.unescape(ch.text or "")))
        if d["url"] and d["title"]:
            entries.append(d)
    return entries


def rss_items(entries, types):
    """Keep article entries, normalise URLs the same way as the search-page parser."""
    path_re = re.compile(r"^/(?:%s)/\d+" % "|".join(re.escape(t) for t in types))
    items, seen = [], set()
    for e in entries:
        p = urlparse(e["url"])
        if (p.hostname or "").lower() not in ("tweakers.net", "www.tweakers.net"):
            continue
        if not path_re.match(p.path):
            continue
        url = "https://tweakers.net" + p.path
        if url in seen:
            continue
        seen.add(url)
        items.append({"url": url, "title": e["title"], "when": e["when"], "text": e["text"]})
    return items


def diagnose(pages):
    """Explain on stderr why no article links were found."""
    for url, body in pages:
        sys.stderr.write("\n--- %s: %d bytes\n" % (url, len(body)))
        m = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
        sys.stderr.write("page title: %s\n" % (clean(m.group(1)) if m else "(none)"))
        low = body.lower()
        flags = [w for w in ("captcha", "cloudflare", "cookie", "consent", "toestemming",
                             "access denied", "robot", "enable javascript",
                             "dpgmedia", "myprivacy") if w in low]
        sys.stderr.write("keywords present: %s\n" % (", ".join(flags) or "none"))
        if "myprivacy" in low or "dpgmedia" in low:
            sys.stderr.write(
                "\nThis is the DPG Media consent gate (it needs JavaScript, so the script cannot\n"
                "click it). Accept the cookies once in your browser, copy the Cookie header of a\n"
                "tweakers.net request (F12 > Network) and pass it with --cookie '...' or in the\n"
                "TWEAKERS_COOKIE environment variable. If you already did, the cookie has\n"
                "probably expired: copy a fresh one.\n")
        hrefs = []
        for h in re.findall(r"href=[\"']([^\"']+)[\"']", body):
            if h not in hrefs:
                hrefs.append(h)
        sys.stderr.write("distinct links: %d, containing '/nieuws/': %d\n" % (
            len(hrefs), sum(1 for h in hrefs if "/nieuws/" in h)))
        for h in hrefs[:15]:
            sys.stderr.write("  %s\n" % h[:110])


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


class ResultParser(HTMLParser):
    """Collects, in document order, article links and <time> stamps."""

    def __init__(self, base_url, types):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.base_url = base_url
        self.path_re = re.compile(
            r"^/(?:%s)/\d+" % "|".join(re.escape(t) for t in types))
        self.events = []      # ("link", url, title) | ("time", str) | ("text", str)
        self._url = None
        self._text = []
        self._label = ""
        self._skip = 0

    def _article_url(self, href):
        if not href:
            return None
        p = urlparse(urljoin(self.base_url, href))
        if (p.hostname or "").lower() not in ("tweakers.net", "www.tweakers.net"):
            return None
        if not self.path_re.match(p.path):
            return None
        return "%s://%s%s" % (p.scheme, p.netloc, p.path)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "a":
            url = self._article_url(a.get("href"))
            if url:
                self._url = url
                self._text = []
                self._label = a.get("title") or a.get("aria-label") or ""
        elif tag == "img" and self._url and a.get("alt"):
            self._label = self._label or a["alt"]
        elif tag == "time" and a.get("datetime"):
            self.events.append(("time", a["datetime"]))

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag == "a" and self._url:
            title = clean(" ".join(self._text)) or clean(self._label)
            self.events.append(("link", self._url, title))
            self._url = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._url is not None:
            self._text.append(data)
        elif data.strip():
            self.events.append(("text", clean(data)))


def parse_iso(s):
    m = re.match(
        r"\s*(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?", s or "")
    if not m:
        return None
    y, mo, d, h, mi, sec = m.groups()
    try:
        return datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0))
    except ValueError:
        return None


def parse_dutch(text, now):
    """Fallback for visible dates like '29 nov 2026 10:15', 'vandaag 09:30'."""
    t = text.lower()
    tm = re.search(r"\b(\d{1,2}):(\d{2})\b", t)
    hh, mm = (int(tm.group(1)), int(tm.group(2))) if tm else (0, 0)
    if hh > 23 or mm > 59:
        hh, mm = 0, 0
    if "vandaag" in t:
        d = now.date()
    elif "gisteren" in t:
        d = now.date() - timedelta(days=1)
    else:
        d = None
        for m in re.finditer(r"\b(\d{1,2})\s+([a-z]{3,9})\.?(?:\s+(\d{4}))?", t):
            mon = MONTHS.get(m.group(2)[:3])
            if not mon:
                continue
            year = int(m.group(3)) if m.group(3) else now.year
            try:
                d = date(year, mon, int(m.group(1)))
            except ValueError:
                continue
            if not m.group(3) and d > now.date():
                d = date(year - 1, mon, int(m.group(1)))
            break
        if d is None:
            return None
    return datetime(d.year, d.month, d.day, hh, mm)


def build_items(events, now):
    """Turn the event stream into one item per article URL, with a timestamp."""
    items, index = [], {}
    for pos, ev in enumerate(events):
        if ev[0] != "link":
            continue
        url, title = ev[1], ev[2]
        if url not in index:
            index[url] = {"url": url, "title": title, "pos": pos, "when": None}
            items.append(index[url])
        elif len(title) > len(index[url]["title"]):
            index[url]["title"] = title

    claimed = set()
    # 1) a <time> after the link, before the next article link
    for n, it in enumerate(items):
        end = items[n + 1]["pos"] if n + 1 < len(items) else len(events)
        seg = events[it["pos"] + 1:end]
        for off, ev in enumerate(seg):
            if ev[0] == "time":
                when = parse_iso(ev[1])
                if when:
                    it["when"] = when
                    claimed.add(it["pos"] + 1 + off)
                    break
        if it["when"] is None:
            texts = [e[1] for e in seg if e[0] == "text"][:12]
            it["when"] = parse_dutch(" ".join(texts), now)
    # 2) a <time> just before the link (date shown above the headline)
    for it in items:
        if it["when"] is not None:
            continue
        for p in range(it["pos"] - 1, max(it["pos"] - 9, -1), -1):
            if events[p][0] == "time" and p not in claimed:
                when = parse_iso(events[p][1])
                if when:
                    it["when"] = when
                    claimed.add(p)
                    break
    return items


# Nationality-style adjectives ("Nederlandse", "Belgische", "Duitse", ...): when one is
# part of the subject we keep the whole phrase, e.g. "Nederlandse zorginstelling Lelie".
ADJ_RE = re.compile(r"^[A-Z][a-z\u00eb\u00ef]+(?:se|sche|ische)$")
# Verbs/adverbs that may sit between the subject and "gehackt" ("X is opnieuw gehackt")
SKIP_BEFORE = set(
    "is ben bent zijn wordt worden was waren blijkt bleek lijkt opnieuw weer ook alweer nog "
    "al nu "
    "deels volledig mogelijk waarschijnlijk zwaar".split())
PUNCT = ".,:;!?\"'()[]\u201c\u201d\u2018\u2019"


def _lead_phrase(tokens, max_words=3):
    """Leading words that look like a name; lowercase words are allowed after an adjective."""
    out = []
    for tok in tokens:
        bare = tok.strip(PUNCT)
        if not bare or bare.lower() in STOP:
            break
        capital = bare[0].isupper() or bare[0].isdigit()
        if not capital and not (out and ADJ_RE.match(out[0])):
            break
        out.append(bare)
        if len(out) >= max_words or re.search(r"[:;,]$", tok):
            break
    return out


def extract_entity(title):
    """Guess who was hacked, from the words just before 'gehackt' in the headline.

    "SAP gehackt"                                  -> SAP
    "Nederlandse zorginstelling Lelie is gehackt"  -> Nederlandse zorginstelling Lelie
    "Klanten van Odido gehackt"                    -> Odido
    """
    m = re.search(r"\bgehackt\w*", title, re.I)
    if m:
        tokens = title[:m.start()].split()
        while tokens and tokens[-1].strip(PUNCT).lower() in SKIP_BEFORE:
            tokens.pop()
        picked = []
        for tok in reversed(tokens):
            bare = tok.strip(PUNCT)
            if not bare or bare.lower() in STOP:
                break
            if picked and re.search(r"[:;,|\u2013\u2014]$", tok):
                break
            picked.append(bare)
            if len(picked) >= 5:
                break
        picked.reverse()
        if picked:
            adj = next((i for i, w in enumerate(picked) if ADJ_RE.match(w)), None)
            picked = picked[adj:] if adj is not None else picked[-3:]
            return " ".join(picked)
        phrase = _lead_phrase(title[m.end():].lstrip(" :;,-\u2013\u2014").split())   # "Gehackt: Nederlandse ... Lelie"
        if phrase:
            return " ".join(phrase)
    m2 = re.search(r"\b(?:bij|van|door)\s+(.+)", title)
    if m2:
        phrase = _lead_phrase(m2.group(1).split())
        if phrase:
            return " ".join(phrase)
    lead = _lead_phrase(title.split())
    if lead:
        return " ".join(lead)
    return "(onbekend)"


# --------------------------------------------------------------------------
# State (new / old)
# --------------------------------------------------------------------------

def default_state_path():
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "tweakers-gehackt", "seen.json")


def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("items"), dict):
            return data
    except (IOError, OSError, ValueError):
        pass
    return {"items": {}}


def save_state(path, state):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def fmt_when(row):
    return row["published"].replace("T", " ")[:16] if row["published"] else "?"


def render_text(rows):
    headers = ["Item", "Gehackt", "When", "New/Old"]
    data = []
    for r in rows:
        title = r["title"] if len(r["title"]) <= 70 else r["title"][:69] + "\u2026"
        data.append([r["entity"], title, fmt_when(r), r["status"]])
    widths = [max(len(str(x[i])) for x in data + [headers]) for i in range(4)]
    line = " | ".join("{:<%d}" % w for w in widths)
    out = [line.format(*headers), "-+-".join("-" * w for w in widths)]
    out += [line.format(*row) for row in data]
    return "\n".join(out)


def render_html(rows, meta):
    th = "padding:6px 10px;border:1px solid #cccccc;background:#f2f2f2;text-align:left;"
    td = "padding:6px 10px;border:1px solid #cccccc;vertical-align:top;"
    new_badge = ('<span style="background:#d9f2d9;color:#1a6b1a;font-weight:bold;'
                 'padding:2px 6px;border-radius:3px;">NEW</span>')
    old_badge = '<span style="color:#888888;">old</span>'
    parts = [
        '<!DOCTYPE html><html><head><meta charset="utf-8"></head>'
        '<body style="font-family:Arial,Helvetica,sans-serif;font-size:14px;">',
        "<p>Tweakers &ldquo;%s&rdquo;: <b>%d new</b> of %d articles "
        "(checked %s)</p>" % (html.escape(meta["keyword"]), meta["new"],
                              meta["total"], html.escape(meta["generated_at"])),
        '<table style="border-collapse:collapse;" cellspacing="0" cellpadding="0">',
        "<tr>" + "".join('<th style="%s">%s</th>' % (th, h)
                         for h in ("Item", "Gehackt", "When", "New/Old")) + "</tr>",
    ]
    for r in rows:
        bg = ' style="background:#f6fff6;"' if r["status"] == "NEW" else ""
        parts.append(
            "<tr%s><td style=\"%s\"><b>%s</b></td><td style=\"%s\"><a href=\"%s\">%s</a></td>"
            "<td style=\"%s;white-space:nowrap;\">%s</td><td style=\"%s\">%s</td></tr>" % (
                bg, td, html.escape(r["entity"]), td, html.escape(r["url"], quote=True),
                html.escape(r["title"]), td, html.escape(fmt_when(r)), td,
                new_badge if r["status"] == "NEW" else old_badge))
    parts.append("</table></body></html>")
    return "\n".join(parts)


def send_mail(to, sender, subject, html_body):
    exe = shutil.which("sendmail") or next(
        (p for p in ("/usr/sbin/sendmail", "/usr/lib/sendmail") if os.path.exists(p)), None)
    if not exe:
        sys.stderr.write("No sendmail binary found; cannot send e-mail.\n")
        return False
    msg = MIMEText(html_body, "html", "utf-8")
    msg["To"] = to
    msg["Subject"] = subject
    if sender:
        msg["From"] = sender
    res = subprocess.run([exe, "-t", "-oi"], input=msg.as_bytes(),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0:
        sys.stderr.write("sendmail failed: %s\n" % res.stderr.decode("utf-8", "replace"))
        return False
    return True


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def parse_args():
    ap = argparse.ArgumentParser(
        description="Check Tweakers search results for a keyword and flag new ones.")
    ap.add_argument("--source", choices=("rss", "search"), default="rss",
                    help="rss: read the Tweakers news feed and filter on the keyword (default); "
                         "search: use the tweakers.net search page (needs consent cookie)")
    ap.add_argument("--rss-url", default=RSS_URL, help="feed to read (default: %s)" % RSS_URL)
    ap.add_argument("--keyword", default="gehackt", help="word to look for (default: gehackt)")
    ap.add_argument("--pages", type=int, default=1, help="result pages to fetch (default 1)")
    ap.add_argument("--types", default="nieuws",
                    help="comma separated URL sections to keep, e.g. nieuws,reviews "
                         "(default: nieuws)")
    ap.add_argument("--match", choices=("title", "any"), default="title",
                    help="title: keyword must be in the headline (default); "
                         "any: headline or feed summary (search page: every hit)")
    ap.add_argument("--state", default=default_state_path(), help="state file for new/old")
    ap.add_argument("--no-save", action="store_true", help="do not update the state file")
    ap.add_argument("--keep-days", type=int, default=14,
                    help="remember articles and keep showing them for this many days "
                         "(default 14, 0 = forever)")
    ap.add_argument("--format", choices=("text", "html", "json"), default="text",
                    help="what to print on stdout (default: text)")
    ap.add_argument("--json-file", help="also write the JSON export to this file")
    ap.add_argument("--html-file", help="also write the HTML table to this file")
    ap.add_argument("--only-new", action="store_true",
                    help="only list NEW items; print/mail nothing when there are none")
    ap.add_argument("--email-to", help="send the HTML table through local sendmail")
    ap.add_argument("--email-from", help="From: address for --email-to")
    ap.add_argument("--from-file", help="parse a saved HTML page instead of downloading")
    ap.add_argument("--user-agent", default=DEFAULT_UA)
    ap.add_argument("--debug", action="store_true", help="print parser diagnostics to stderr")
    ap.add_argument("--save-html", help="save the downloaded first page to this file")
    ap.add_argument("--cookie", default=os.environ.get("TWEAKERS_COOKIE"),
                    help="Cookie header copied from your browser after accepting the consent, "
                         "e.g. 'name=value; name2=value2' (or set env TWEAKERS_COOKIE)")
    ap.add_argument("--no-consent", action="store_true",
                    help="do not try to press the consent 'akkoord' button")
    return ap.parse_args()


def main():
    args = parse_args()
    now = datetime.now()
    types = [t.strip() for t in args.types.split(",") if t.strip()]

    jar_path = os.path.join(os.path.dirname(os.path.abspath(args.state)), "cookies.txt")
    jar = LWPCookieJar(jar_path)
    try:
        jar.load(ignore_discard=True)
    except (IOError, OSError, ValueError):
        pass
    opener = build_opener(HTTPCookieProcessor(jar))

    if args.source == "rss":
        pages = []
        if args.from_file:
            with open(args.from_file, "r", encoding="utf-8", errors="replace") as fh:
                feed_body = fh.read()
        else:
            try:
                feed_body, _final = fetch(opener, args.rss_url, args.user_agent,
                                          cookie=args.cookie)
            except (HTTPError, URLError, OSError) as exc:
                sys.stderr.write("Download failed for %s: %s\n" % (args.rss_url, exc))
                return 2
        if args.save_html:
            with open(args.save_html, "w", encoding="utf-8") as fh:
                fh.write(feed_body)
            sys.stderr.write("Saved feed to %s\n" % args.save_html)
        try:
            entries = parse_feed(feed_body)
        except ET.ParseError as exc:
            sys.stderr.write("%s is not a valid RSS/Atom feed (%s).\n" % (args.rss_url, exc))
            diagnose([(args.rss_url, feed_body)])
            return 3
        items = rss_items(entries, types)
        if args.debug:
            sys.stderr.write("feed entries=%d kept=%d\n" % (len(entries), len(items)))
            for i in items:
                sys.stderr.write("  %s | %s | %s\n" % (i["when"], i["title"][:70], i["url"]))
        if not entries:
            sys.stderr.write("No feed entries found in %s - got something else "
                             "(consent page or block?).\n" % args.rss_url)
            diagnose([(args.rss_url, feed_body)])
            return 3
        if not items:
            sys.stderr.write("Feed has %d entries but none under /%s/. Sample links:\n" % (
                len(entries), "|".join(types)))
            for e in entries[:5]:
                sys.stderr.write("  %s\n" % e["url"])
            sys.stderr.write("Use --types to include other sections.\n")
            return 3
    else:
        pages = []
        if args.from_file:
            with open(args.from_file, "r", encoding="utf-8", errors="replace") as fh:
                pages.append((SEARCH_URL, fh.read()))
        else:
            for p in range(1, max(args.pages, 1) + 1):
                params = {"keyword": args.keyword}
                if p > 1:
                    params["page"] = p
                url = SEARCH_URL + "?" + urlencode(params)
                try:
                    body, final = fetch(opener, url, args.user_agent, cookie=args.cookie)
                    if p == 1 and not args.no_consent and not has_articles(final, body, types):
                        how = accept_consent(opener, final, body, args.user_agent, args.cookie)
                        if how:
                            sys.stderr.write("Consent page detected; pressed accept via %s\n" % how)
                            body, final = fetch(opener, url, args.user_agent, cookie=args.cookie)
                    pages.append((url, body))
                    if final.split("#")[0] != url:
                        sys.stderr.write("Note: redirected to %s\n" % final)
                except (HTTPError, URLError, OSError) as exc:
                    sys.stderr.write("Download failed for %s: %s\n" % (url, exc))
                    if p == 1:
                        return 2
                    break
                if p < args.pages:
                    time.sleep(1.5)

        if not args.from_file:
            try:
                os.makedirs(os.path.dirname(jar_path), exist_ok=True)
                jar.save(ignore_discard=True)
            except (IOError, OSError):
                pass

        if args.save_html and pages:
            with open(args.save_html, "w", encoding="utf-8") as fh:
                fh.write(pages[0][1])
            sys.stderr.write("Saved first page to %s\n" % args.save_html)

        events = []
        for url, body in pages:
            parser = ResultParser(url, types)
            parser.feed(body)
            parser.close()
            events.extend(parser.events)

        items = build_items(events, now)
        if args.debug:
            sys.stderr.write("events=%d article links=%d with time=%d\n" % (
                len(events), len(items), sum(1 for i in items if i["when"])))
            for i in items:
                sys.stderr.write("  %s | %s | %s\n" % (i["when"], i["title"][:70], i["url"]))
        if not items:
            diagnose(pages)
            sys.stderr.write(
                "No article links found. Tweakers may have changed its layout or blocked the "
                "request. Try --debug, or save the page from your browser and use --from-file.\n")
            return 3

    kw = args.keyword.lower()
    if args.match == "title":
        items = [i for i in items if kw in i["title"].lower()]
    elif args.source == "rss":
        items = [i for i in items if kw in (i["title"] + " " + i.get("text", "")).lower()]

    state = load_state(args.state)
    seen = state["items"]
    stamp = now.strftime("%Y-%m-%d %H:%M")
    cutoff = now - timedelta(days=args.keep_days) if args.keep_days > 0 else None
    scope = "%s|%s" % (kw, args.match)

    def too_old(published, first_seen):
        if cutoff is None:
            return False
        when = parse_iso(published) or parse_iso(first_seen)
        return bool(when and when < cutoff)

    rows, current = [], set()
    for it in items:                       # articles found in this run
        current.add(it["url"])
        is_new = it["url"] not in seen
        row = {
            "entity": extract_entity(it["title"]),
            "title": it["title"],
            "url": it["url"],
            "published": it["when"].isoformat() if it["when"] else None,
            "status": "NEW" if is_new else "old",
            "first_seen": stamp if is_new else seen[it["url"]].get("first_seen", stamp),
        }
        if not too_old(row["published"], row["first_seen"]):
            rows.append(row)
    for url, rec in seen.items():          # stored articles that left the feed
        if url in current or rec.get("scope", scope) != scope or not rec.get("title"):
            continue
        if too_old(rec.get("published"), rec.get("first_seen")):
            continue
        rows.append({
            "entity": extract_entity(rec["title"]),
            "title": rec["title"],
            "url": url,
            "published": rec.get("published"),
            "status": "old",
            "first_seen": rec.get("first_seen", stamp),
        })
    rows.sort(key=lambda r: r["published"] or "", reverse=True)

    if not args.no_save:
        for r in rows:
            if r["url"] in current:
                seen[r["url"]] = {"first_seen": r["first_seen"], "title": r["title"],
                                  "published": r["published"], "scope": scope}
        for url in list(seen):
            if too_old(seen[url].get("published"), seen[url].get("first_seen")):
                del seen[url]
        save_state(args.state, state)

    new_count = sum(1 for r in rows if r["status"] == "NEW")
    shown = [r for r in rows if r["status"] == "NEW"] if args.only_new else rows
    meta = {"keyword": args.keyword, "generated_at": stamp,
            "total": len(rows), "new": new_count}

    if args.only_new and not shown:
        return 0

    source_url = (args.rss_url if args.source == "rss"
                  else SEARCH_URL + "?" + urlencode({"keyword": args.keyword}))
    export = dict(meta, source=source_url, items=shown)
    html_doc = render_html(shown, meta)
    if args.json_file:
        with open(args.json_file, "w", encoding="utf-8") as fh:
            json.dump(export, fh, ensure_ascii=False, indent=2)
    if args.html_file:
        with open(args.html_file, "w", encoding="utf-8") as fh:
            fh.write(html_doc)
    if args.email_to:
        subject = "Tweakers '%s': %d new" % (args.keyword, new_count)
        send_mail(args.email_to, args.email_from, subject, html_doc)

    if args.format == "json":
        print(json.dumps(export, ensure_ascii=False, indent=2))
    elif args.format == "html":
        print(html_doc)
    else:
        print("%d new / %d total  (checked %s)\n" % (new_count, len(rows), stamp))
        print(render_text(shown) if shown else "(no matching articles)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
