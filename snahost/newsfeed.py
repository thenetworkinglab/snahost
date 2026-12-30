# SPDX-License-Identifier: GPL-3.0-or-later
"""The data behind the NEWS application: weather, market quotes and news
headlines, fetched in the background and cached, so the SNA loop never
waits on the internet.

Sources, none of which needs an API key:
    weather   Open-Meteo                https://open-meteo.com/
    markets   Yahoo Finance chart API   (unofficial, delayed quotes)
    news      any RSS 2.0 or Atom feeds
    social    Bluesky's public API, and Mastodon servers' (public posts,
              no account needed)

The pages are fetched with curl run as the user who ran sudo, never as
root.  Settings come from ~/.config/snahost/news.json (that user's home):

    {"location": {"name": "Toronto", "lat": 43.65, "lon": -79.38},
     "tickers": ["IBM", "^GSPTSE"],
     "feeds": [["NPR", "https://feeds.npr.org/1001/rss.xml"]],
     "social": ["@bsky.app", "@Mastodon@mastodon.social"]}

Anything left out keeps its default.  A source that fails keeps its last
data, marked stale.
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import subprocess
import threading
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import __version__

log = logging.getLogger("snahost")

USER_AGENT = "snahost-news/" + __version__
MAX_BYTES = 2_000_000
# curl --fail's message when a site turns the request away. 403 is a
# paywall or bot wall and means it, so the site is left alone at once;
# 401 can be a passing fault, so only after this many in a row
REFUSED = re.compile(r"returned error: (401|403)\b")
TRIES_401 = 3

DEFAULTS = {
    # IBM's mainframe home; set your own in ~/.config/snahost/news.json
    "location": {"name": "Poughkeepsie NY", "lat": 41.70, "lon": -73.92},
    "tickers": ["IBM", "AAPL", "MSFT", "^DJI", "^GSPC", "^IXIC"],
    "names": {"^DJI": "DOW", "^GSPC": "S&P 500", "^IXIC": "NASDAQ",
              "^GSPTSE": "TSX", "^FTSE": "FTSE 100", "^N225": "NIKKEI"},
    "feeds": [["BBC", "https://feeds.bbci.co.uk/news/world/rss.xml"],
              ["GUARD", "https://www.theguardian.com/world/rss"],
              ["NPR", "https://feeds.npr.org/1001/rss.xml"],
              ["HN", "https://hnrss.org/frontpage"]],
    # Bluesky (@name.example) and Mastodon (@name@server) accounts whose
    # posts take turns with the headlines; none by default
    "social": [],
    "refresh": {"weather": 900, "markets": 300, "news": 600, "social": 600},
    "stories": 60,
    # world clocks on a wide screen, after the weather's own place
    "clocks": [["LONDON", "Europe/London"],
               ["NEW YORK", "America/New_York"],
               ["LOS ANGELES", "America/Los_Angeles"],
               ["TOKYO", "Asia/Tokyo"],
               ["SYDNEY", "Australia/Sydney"],
               ["HONG KONG", "Asia/Hong_Kong"],
               ["DUBAI", "Asia/Dubai"]],
    "per_feed": 15,
    # fetch each story's web page for its full text (the wire screen and
    # the story view), one page every article_gap seconds
    "articles": True,
    "article_gap": 3,
    # what LIVE mode shows (newsapp.NewsApp)
    "display": {
        "rotation": ["dash", "wire", "clock"],   # screens, in turn
        "dash_secs": 60,           # how long the dashboard stays up
        "clock_secs": 20,          # and the big clock
        "type_cps": 60,            # wire screen typing speed, characters/s
        "side": ["clocks"],        # the third panel: "clocks", "network"
        "side_secs": 20,           # and how long each stays, if more than one
        "orbit": True,             # the boxes move round the screen
        "wire_pages": 3,           # at most this many pages of a story
        "page_hold": 6,            # seconds to read each typed page
        "crawl_cps": 6,            # headline crawl speed; 0 = no crawl
        "post_lines": 6,           # at most this many lines for a post
        "saver_minutes": 20,       # LIVE this long untouched: screen saver
                                   # (none while the boxes go round)
        "saver_move": 15,          # it moves every this many seconds
        "frame": 0.25,             # seconds between animation frames
        "rest": 1.0,               # and after each, this many times as long
                                   # as the terminal took to answer it
    },
}

# WMO weather codes (Open-Meteo), in the terse style of the era
WMO = {0: "CLEAR", 1: "MAINLY CLEAR", 2: "PARTLY CLOUDY", 3: "OVERCAST",
       45: "FOG", 48: "FREEZING FOG", 51: "LIGHT DRIZZLE", 53: "DRIZZLE",
       55: "HEAVY DRIZZLE", 56: "FREEZING DRIZZLE", 57: "FREEZING DRIZZLE",
       61: "LIGHT RAIN", 63: "RAIN", 65: "HEAVY RAIN",
       66: "FREEZING RAIN", 67: "FREEZING RAIN", 71: "LIGHT SNOW",
       73: "SNOW", 75: "HEAVY SNOW", 77: "SNOW GRAINS",
       80: "SHOWERS", 81: "SHOWERS", 82: "HEAVY SHOWERS",
       85: "SNOW SHOWERS", 86: "SNOW SHOWERS", 95: "THUNDERSTORMS",
       96: "THUNDER, HAIL", 99: "THUNDER, HAIL"}


# -- text --------------------------------------------------------------------
_TAG = re.compile(r"<[^>]*>")
_SPACE = re.compile(r"\s+")
_PLAIN = {"‘": "'", "’": "'", "‚": ",", "“": '"', "”": '"', "„": '"',
          "–": "-", "—": "-", "−": "-", "‐": "-", "‑": "-", "…": "...",
          "•": "*", "·": "-", "×": "x", " ": " ", "€": "EUR", "£": "GBP",
          # letters with no Unicode decomposition to a base letter
          "Ł": "L", "ł": "l", "Đ": "D", "đ": "d", "ı": "i", "Œ": "OE",
          "œ": "oe", "Ħ": "H", "ħ": "h", "Ŧ": "T", "ŧ": "t"}


def clean_text(s: Optional[str]) -> str:
    """Feed text as a 3270 can show it: tags and entities gone, curly
    quotes and dashes made plain, accented letters kept where code page
    037 has them (it has Latin-1's), others reduced to their base letter,
    and anything else removed."""
    if not s:
        return ""
    s = html.unescape(_TAG.sub(" ", html.unescape(s)))
    out = []
    for ch in s:
        ch = _PLAIN.get(ch, ch)
        if len(ch) == 1 and ord(ch) > 0x7E:
            try:
                ch.encode("cp037")
                if ord(ch) < 0xA0 or not ch.isprintable():
                    ch = " "
            except UnicodeEncodeError:
                ch = unicodedata.normalize("NFKD", ch).encode(
                    "ascii", "ignore").decode()
        elif len(ch) == 1 and ord(ch) < 0x20:
            ch = " "
        out.append(ch)
    return _SPACE.sub(" ", "".join(out)).strip()


# -- the data ------------------------------------------------------------------
@dataclass
class Weather:
    place: str
    temp: Optional[float] = None
    code: Optional[int] = None
    wind: Optional[float] = None
    days: List[Tuple[str, int, float, float]] = field(default_factory=list)
    tz: str = ""                         # the place's time zone (IANA)
    sun: Optional[Tuple[str, str]] = None    # today's sunrise, sunset: HH:MM

    @property
    def sky(self) -> str:
        return WMO.get(self.code, "?") if self.code is not None else "?"


@dataclass
class Quote:
    symbol: str
    name: str
    price: float
    change: float
    pct: float
    closes: List[float]
    currency: str = ""


@dataclass
class Story:
    source: str
    title: str
    summary: str = ""
    link: str = ""
    when: Optional[float] = None       # seconds since the epoch
    # "news", or "post": then source is BSKY or MASTO, title the
    # @handle and summary the post's text
    kind: str = "news"


@dataclass
class Section:
    """One kind of data: what was last fetched, when, and whether the
    latest attempt failed."""
    data: object = None
    at: Optional[float] = None
    error: str = ""

    @property
    def stale(self) -> bool:
        return bool(self.error)


# -- parsing -----------------------------------------------------------------
def weather_url(loc: dict) -> str:
    q = {"latitude": loc["lat"], "longitude": loc["lon"],
         "current": "temperature_2m,weather_code,wind_speed_10m",
         "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                  "sunrise,sunset",
         "timezone": "auto", "forecast_days": 4}
    return "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q)


def parse_weather(body: bytes, place: str) -> Weather:
    d = json.loads(body)
    cur, day = d.get("current", {}), d.get("daily", {})
    w = Weather(place=place, temp=cur.get("temperature_2m"),
                code=cur.get("weather_code"), wind=cur.get("wind_speed_10m"),
                tz=str(d.get("timezone") or ""))
    rise, sets = day.get("sunrise") or [None], day.get("sunset") or [None]
    if rise[0] and sets[0]:          # local times, "2026-12-02T07:51"
        w.sun = (str(rise[0])[-5:], str(sets[0])[-5:])
    for date, code, hi, lo in zip(day.get("time", []),
                                  day.get("weather_code", []),
                                  day.get("temperature_2m_max", []),
                                  day.get("temperature_2m_min", [])):
        if None not in (code, hi, lo):
            w.days.append((date, int(code), float(hi), float(lo)))
    if w.temp is None and not w.days:
        raise ValueError("no weather in the reply")
    return w


def quote_url(symbol: str) -> str:
    return ("https://query1.finance.yahoo.com/v8/finance/chart/%s"
            "?range=1mo&interval=1d" % urllib.parse.quote(symbol))


def parse_quote(body: bytes, symbol: str, names: Dict[str, str]) -> Quote:
    r = json.loads(body)["chart"]["result"][0]
    meta = r["meta"]
    closes = [c for c in r["indicators"]["quote"][0].get("close", [])
              if c is not None]
    price = float(meta.get("regularMarketPrice") or closes[-1])
    prev = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose")
    change = price - float(prev) if prev else 0.0
    pct = change / float(prev) * 100 if prev else 0.0
    name = names.get(symbol) or symbol
    return Quote(symbol=symbol, name=name, price=price, change=change,
                 pct=pct, closes=closes, currency=meta.get("currency", ""))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name: str):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _when(text: Optional[str]) -> Optional[float]:
    if not text:
        return None
    try:
        return parsedate_to_datetime(text.strip()).timestamp()   # RSS
    except (TypeError, ValueError, IndexError):
        pass
    try:                                                    # Atom (ISO 8601)
        from datetime import datetime
        return datetime.fromisoformat(text.strip().replace("Z", "+00:00")
                                      ).timestamp()
    except ValueError:
        return None


def parse_feed(body: bytes, source: str) -> List[Story]:
    """RSS 2.0 <item>s or Atom <entry>s."""
    root = ET.fromstring(body)
    out = []
    for el in root.iter():
        kind = _local(el.tag)
        if kind not in ("item", "entry"):
            continue
        title = clean_text((_child(el, "title") is not None
                            and _child(el, "title").text) or "")
        if not title:
            continue
        summ = _child(el, "description")
        if summ is None:
            summ = _child(el, "summary")
        if summ is None:
            summ = _child(el, "content")
        link = _child(el, "link")
        href = ""
        if link is not None:
            href = (link.text or link.get("href") or "").strip()
        when = _child(el, "pubDate")
        if when is None:
            when = _child(el, "updated")
        if when is None:
            when = _child(el, "published")
        out.append(Story(source=source, title=title,
                         summary=clean_text(summ.text if summ is not None
                                            else ""),
                         link=href,
                         when=_when(when.text if when is not None else None)))
    return out


# -- article pages -------------------------------------------------------------
_SKIP_TAGS = {"script", "style", "noscript", "nav", "footer", "header",
              "aside", "form", "figure", "figcaption", "button", "svg",
              "template", "select", "iframe"}
_VOID_TAGS = {"br", "img", "hr", "meta", "link", "input", "source", "wbr",
              "area", "base", "col", "embed", "param", "track"}
_BOILER = re.compile(r"(?i)^(advertisement|sign up|subscribe|copyright|"
                     r"read more|related:|follow us|share this|"
                     r"this article|we use cookies|image source|"
                     r"getty images|photograph:)")
ARTICLE_MAX = 8000


class _Paragraphs(HTMLParser):
    """The text of each <p> on a page, noting which were inside <article>
    or <main>, and leaving out navigation, scripts, captions and such."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: List[str] = []
        self.skip = 0
        self.main = 0
        self.cur: Optional[List[str]] = None
        self.paras: List[Tuple[str, bool]] = []

    def handle_starttag(self, tag, attrs):
        if tag in _VOID_TAGS:
            if tag == "br" and self.cur is not None:
                self.cur.append(" ")
            return
        self.stack.append(tag)
        if tag in _SKIP_TAGS:
            self.skip += 1
        elif tag in ("article", "main"):
            self.main += 1
        elif tag == "p" and not self.skip:
            self._end()
            self.cur = []

    def handle_endtag(self, tag):
        if tag in _VOID_TAGS or tag not in self.stack:
            return
        while self.stack:                     # close anything left open
            t = self.stack.pop()
            if t in _SKIP_TAGS:
                self.skip -= 1
            elif t in ("article", "main"):
                self.main -= 1
            elif t == "p":
                self._end()
            if t == tag:
                break

    def handle_data(self, data):
        if self.cur is not None and not self.skip:
            self.cur.append(data)

    def _end(self):
        if self.cur is not None:
            self.paras.append(("".join(self.cur), self.main > 0))
            self.cur = None

    def close(self):
        super().close()
        self._end()


def page_text(body: bytes) -> str:
    m = re.search(rb"""charset=["']?([A-Za-z0-9_-]+)""", body[:4096])
    enc = m.group(1).decode("ascii") if m else "utf-8"
    try:
        return body.decode(enc, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


def extract_article(body: bytes) -> str:
    """A story's text from its web page: its paragraphs, plain, separated
    by blank lines; "" when nothing that reads like a story is found
    (a script-built page, a paywall, a video)."""
    p = _Paragraphs()
    try:
        p.feed(page_text(body))
        p.close()
    except Exception:                                # noqa: BLE001
        return ""

    def keep(t: str) -> bool:
        return (len(t) >= 40 and any(c.islower() for c in t)
                and not _BOILER.match(t))
    paras = [(clean_text(t), m) for t, m in p.paras]
    main = [t for t, m in paras if m and keep(t)]
    chosen = main if sum(map(len, main)) >= 200 else [
        t for t, _ in paras if keep(t)]
    out, n = [], 0
    for t in dict.fromkeys(chosen):                  # drop repeats
        if n + len(t) > ARTICLE_MAX:
            break
        out.append(t)
        n += len(t) + 2
    text = "\n\n".join(out)
    return text if len(text) >= 200 else ""


# -- Bluesky and Mastodon ------------------------------------------------------
BSKY_API = "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
_BSKY_HANDLE = re.compile(r"^(did:[a-z]+:[A-Za-z0-9._:%-]+|"
                          r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
                          r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+)$")
_MASTO_USER = re.compile(r"^[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*$")
# Bluesky's own labels for posts not to put on a shared screen
BSKY_HIDE = {"porn", "sexual", "nudity", "graphic-media", "gore", "!hide"}


def social_account(name: str) -> Tuple[str, str, str]:
    """("bsky", handle, "") or ("masto", user, server) for "@name.example"
    or "@name@server"; ValueError if it is neither."""
    n = str(name).strip().lstrip("@")
    if "@" in n:
        user, _, server = n.partition("@")
        if _MASTO_USER.match(user) and _BSKY_HANDLE.match(server) \
                and not server.startswith("did:"):
            return "masto", user, server.lower()
    elif _BSKY_HANDLE.match(n):
        return "bsky", n if n.startswith("did:") else n.lower(), ""
    raise ValueError("not a Bluesky or Mastodon name: %r" % name)


def bluesky_url(handle: str, n: int = 30) -> str:
    return BSKY_API + "?" + urllib.parse.urlencode(
        {"actor": handle, "limit": n, "filter": "posts_no_replies"})


def _paras(lines) -> str:
    """Paragraphs of a post, made plain, a blank line between."""
    return "\n\n".join(t for t in (clean_text(x) for x in lines) if t)


def parse_bluesky(body: bytes, handle: str) -> List[Story]:
    """An author feed: their own posts, not reposts, replies or posts
    labelled as adult or graphic."""
    out = []
    for item in json.loads(body).get("feed", []):
        if item.get("reason"):                       # a repost
            continue
        post = item.get("post") or {}
        rec = post.get("record") or {}
        if "reply" in rec:
            continue
        if {lab.get("val") for lab in post.get("labels") or []} & BSKY_HIDE:
            continue
        text = _paras(str(rec.get("text") or "").split("\n"))
        if not text:
            continue                                 # a picture alone
        who = (post.get("author") or {}).get("handle") or handle
        rkey = str(post.get("uri", "")).rsplit("/", 1)[-1]
        out.append(Story(source="BSKY", title="@" + who, summary=text,
                         link="https://bsky.app/profile/%s/post/%s"
                              % (who, rkey) if rkey else "",
                         when=_when(rec.get("createdAt")
                                    or post.get("indexedAt")),
                         kind="post"))
    return out


def mastodon_lookup_url(user: str, server: str) -> str:
    return "https://%s/api/v1/accounts/lookup?%s" % (
        server, urllib.parse.urlencode({"acct": user}))


def mastodon_url(server: str, account_id: str, n: int = 20) -> str:
    return "https://%s/api/v1/accounts/%s/statuses?%s" % (
        server, urllib.parse.quote(account_id, safe=""),
        urllib.parse.urlencode({"exclude_replies": "true",
                                "exclude_reblogs": "true", "limit": n}))


_INVISIBLE = re.compile(r'<span class="invisible">.*?</span>', re.S)
_ELLIPSIS = re.compile(r'<span class="ellipsis">(.*?)</span>', re.S)
_INLINE = re.compile(r"</?(?:a|span)\b[^>]*>", re.I)
_BREAK = re.compile(r"<br\s*/?>|</p>", re.I)


def masto_text(content: str) -> str:
    """A status's HTML as plain paragraphs: links as Mastodon shows
    them (cut short with ...), hashtags and mentions kept whole."""
    s = _INVISIBLE.sub("", content or "")
    s = _ELLIPSIS.sub(lambda m: m.group(1) + "...", s)
    s = _INLINE.sub("", s)
    return _paras(_BREAK.sub("\n", s).split("\n"))


def parse_mastodon(body: bytes, handle: str) -> List[Story]:
    """An account's statuses: public, its own, not replies (a thread's
    later posts included) or boosts.  A post behind a content warning
    shows the warning only."""
    out = []
    for st in json.loads(body):
        if st.get("reblog") or st.get("in_reply_to_id") \
                or st.get("visibility", "public") != "public":
            continue
        cw = clean_text(st.get("spoiler_text"))
        text = ("CW: " + cw) if cw else masto_text(st.get("content", ""))
        if not text:
            continue
        out.append(Story(source="MASTO", title=handle, summary=text,
                         link=str(st.get("url") or ""),
                         when=_when(st.get("created_at")), kind="post"))
    return out


# -- fetching ----------------------------------------------------------------
def site(link: str) -> str:
    """The host a link points at, lower case."""
    try:
        return (urllib.parse.urlsplit(link).hostname or "").lower()
    except ValueError:
        return ""


def fetch_as_user(url: str) -> bytes:
    """GET url with curl, run as the user who ran sudo (never as root)."""
    from .ptyproc import become, target_user, user_env
    user = target_user()
    p = subprocess.run(
        ["curl", "-sSL", "--fail", "--max-time", "20", "--max-filesize",
         str(MAX_BYTES), "-A", USER_AGENT, url],
        capture_output=True, env=user_env(user), timeout=30,
        preexec_fn=lambda: become(user))
    if p.returncode != 0:
        raise OSError(p.stderr.decode("utf-8", "replace").strip()
                      or "curl exit %d" % p.returncode)
    return p.stdout[:MAX_BYTES]


def config_path() -> str:
    """~/.config/snahost/news.json in the home of the user who ran sudo."""
    from .ptyproc import target_user
    try:
        user = target_user()
    except Exception:                                # plain root
        user = None
    home = user.pw_dir if user is not None else os.path.expanduser("~")
    return os.path.join(home, ".config", "snahost", "news.json")


def load_config(path: Optional[str] = None) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))           # a deep copy
    path = path or config_path()
    try:
        with open(path) as f:
            mine = json.load(f)
    except FileNotFoundError:
        return cfg
    except (OSError, ValueError) as e:
        log.warning("news: cannot read %s (%s); using the defaults", path, e)
        return cfg
    for key, value in mine.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    log.info("news: settings from %s", path)
    return cfg


def headlines_only(cfg: dict) -> dict:
    """--news-headlines: the settings with the wire, which types out one
    story at a time, taken out of LIVE mode's rotation."""
    show = cfg["display"]
    show["rotation"] = [x for x in show.get("rotation") or []
                        if x != "wire"] or ["dash"]
    return cfg


class NewsService:
    """Fetches each kind of data on its own schedule in one background
    thread.  `version` goes up whenever anything new arrives; the screens
    read `weather`, `markets` and `news` (each a Section) at any time."""

    def __init__(self, cfg: Optional[dict] = None,
                 fetch: Callable[[str], bytes] = fetch_as_user,
                 clock: Callable[[], float] = time.time):
        self.cfg = cfg or load_config()
        self.fetch, self.clock = fetch, clock
        self.weather, self.markets, self.news = Section(), Section(), Section()
        self.social = Section()              # Bluesky and Mastodon posts
        self.masto_ids: Dict[Tuple[str, str], str] = {}   # (user, server)
        self.version = 0
        self.lock = threading.Lock()
        self.due = {"weather": 0.0, "markets": 0.0, "news": 0.0,
                    "social": 0.0}
        self.wake = threading.Event()
        self.stopping = False
        self.thread: Optional[threading.Thread] = None
        # full story text by link ("" = tried, nothing usable); links still
        # to fetch, the wanted ones first
        self.articles: Dict[str, str] = {}
        self.article_queue: List[str] = []
        # sites that turned a story page away: headlines only from them
        self.refused: Set[str] = set()
        self.denied: Dict[str, int] = {}     # 401s in a row, by site

    @property
    def place(self) -> str:
        return str(self.cfg["location"].get("name", "")).upper()

    # -- full stories ------------------------------------------------------------
    def text_for(self, story: Story) -> str:
        """The story's full text if its page has been fetched, else the
        feed's summary."""
        return self.articles.get(story.link) or story.summary

    def has_article(self, story: Story) -> bool:
        return bool(self.articles.get(story.link))

    def _wanted(self, link: str) -> bool:
        return (link.startswith("http") and link not in self.articles
                and site(link) not in self.refused)

    def want_article(self, story: Story) -> None:
        """Fetch this story's page next (it is about to be shown)."""
        link = story.link
        if story.kind != "news" or not self.cfg.get("articles") \
                or not self._wanted(link):
            return
        with self.lock:
            if link in self.article_queue:
                self.article_queue.remove(link)
            self.article_queue.insert(0, link)
        self.wake.set()

    def _queue_articles(self, stories: List[Story]) -> None:
        if not self.cfg.get("articles"):
            return
        links = [s.link for s in stories]
        with self.lock:
            keep = set(links)
            for old in [k for k in self.articles if k not in keep]:
                del self.articles[old]          # gone from the feeds
            self.article_queue = [k for k in self.article_queue if k in keep]
            for link in links:
                if self._wanted(link) and link not in self.article_queue:
                    self.article_queue.append(link)

    def fetch_article(self) -> bool:
        """Fetch the next queued story page; False when none is queued."""
        with self.lock:
            if not self.article_queue:
                return False
            link = self.article_queue.pop(0)
        host = site(link)
        try:
            text = extract_article(self.fetch(link))
            self.denied.pop(host, None)
        except Exception as e:                       # noqa: BLE001
            msg = str(e).splitlines()[0][:80] if str(e) else repr(e)
            refused = REFUSED.search(msg)
            code = refused.group(1) if refused else ""
            if code == "401":
                self.denied[host] = self.denied.get(host, 0) + 1
            if code == "403" or self.denied.get(host, 0) >= TRIES_401:
                self._refuse(host, code)
            else:
                log.info("news: article %s: %s", link[:80], msg)
            text = ""
        with self.lock:
            self.articles[link] = text
            self.version += 1
        return True

    def _refuse(self, host: str, code: str) -> None:
        """Stop asking a site that turns its pages away (a 403, or
        TRIES_401 401s in a row): its stories keep their feed summaries."""
        with self.lock:
            if host in self.refused:
                return
            self.refused.add(host)
            self.article_queue = [k for k in self.article_queue
                                  if site(k) != host]
        log.info("news: %s refuses story pages (%s); headlines and "
                 "summaries only from it", host, code)

    # -- one round of each kind ------------------------------------------------
    def refresh(self, kind: str) -> None:
        try:
            data = getattr(self, "_get_" + kind)()
        except Exception as e:                       # noqa: BLE001
            msg = str(e).splitlines()[0][:120] if str(e) else type(e).__name__
            log.warning("news: %s: %s", kind, msg)
            with self.lock:
                getattr(self, kind).error = msg
                self.version += 1
            return
        with self.lock:
            sec = getattr(self, kind)
            sec.data, sec.at, sec.error = data, self.clock(), ""
            self.version += 1
        if kind == "news":
            self._queue_articles(data)

    def _get_weather(self) -> Weather:
        loc = self.cfg["location"]
        return parse_weather(self.fetch(weather_url(loc)),
                             clean_text(loc.get("name", "")).upper())

    def _get_markets(self) -> List[Quote]:
        out, errors = [], []
        for sym in self.cfg["tickers"]:
            try:
                out.append(parse_quote(self.fetch(quote_url(sym)), sym,
                                       self.cfg.get("names", {})))
            except Exception as e:                   # noqa: BLE001
                errors.append("%s: %s" % (sym, e))
        if not out:
            raise OSError("; ".join(errors) or "no tickers")
        return out

    def _get_news(self) -> List[Story]:
        per_feed, errors = [], []
        for name, url in self.cfg["feeds"]:
            try:
                got = parse_feed(self.fetch(url), name)
                got.sort(key=lambda s: -(s.when or 0))
                per_feed.append(got)
            except Exception as e:                   # noqa: BLE001
                errors.append("%s: %s" % (name, e))
        if not any(per_feed):
            raise OSError("; ".join(errors) or "no feeds")
        # newest first across all the feeds; each feed gives at most its
        # newest per_feed stories, so a busy one (Hacker News) can't crowd
        # out the rest
        cap = int(self.cfg.get("per_feed", 15))
        stories = [st for f in per_feed for st in f[:cap]]
        stories.sort(key=lambda st: -(st.when or 0))
        return stories[:int(self.cfg.get("stories", 60))]

    def _get_social(self) -> List[Story]:
        names = self.cfg.get("social") or []
        if isinstance(names, str):
            names = [names]
        cap = int(self.cfg.get("per_feed", 15))
        posts, errors, tried = [], [], 0
        for name in names:
            try:
                net, user, server = social_account(name)
            except ValueError as e:
                errors.append(str(e))
                continue
            tried += 1
            try:
                if net == "bsky":
                    got = parse_bluesky(self.fetch(bluesky_url(user)), user)
                else:
                    got = parse_mastodon(self.fetch(mastodon_url(
                        server, self._masto_id(user, server))),
                        "@%s@%s" % (user, server))
            except Exception as e:                   # noqa: BLE001
                errors.append("@%s: %s" % (name.lstrip("@"),
                                           str(e).splitlines()[0][:80]
                                           if str(e) else repr(e)))
                continue
            got.sort(key=lambda p: -(p.when or 0))
            posts += got[:cap]
        if errors:
            log.info("news: social: %s", "; ".join(errors))
        if tried and not posts and errors:
            raise OSError("; ".join(errors))
        posts.sort(key=lambda p: -(p.when or 0))
        return posts[:int(self.cfg.get("stories", 60))]

    def _masto_id(self, user: str, server: str) -> str:
        """A Mastodon account's id on its server, looked up once."""
        key = (user.lower(), server)
        if key not in self.masto_ids:
            got = json.loads(self.fetch(mastodon_lookup_url(user, server)))
            self.masto_ids[key] = str(got["id"])
        return self.masto_ids[key]

    # -- the thread ------------------------------------------------------------
    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="news")
        self.thread.start()

    def refresh_soon(self) -> None:
        """Fetch everything again now (PF5)."""
        for k in self.due:
            self.due[k] = 0.0
        self.wake.set()

    def stop(self) -> None:
        self.stopping = True
        self.wake.set()

    def _run(self) -> None:
        while not self.stopping:
            now = self.clock()
            for kind, at in list(self.due.items()):
                if self.stopping:
                    return
                if now >= at:
                    self.refresh(kind)
                    self.due[kind] = self.clock() + float(
                        self.cfg["refresh"].get(kind, 600))
            if self.stopping:
                return
            wait = max(1.0, min(self.due.values()) - self.clock())
            if self.fetch_article():
                wait = min(wait, float(self.cfg.get("article_gap", 3)))
            self.wake.wait(min(wait, 60))
            self.wake.clear()
