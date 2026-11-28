# SPDX-License-Identifier: GPL-3.0-or-later
"""The data behind the NEWS application: weather, market quotes and news
headlines, fetched in the background and cached, so the SNA loop never
waits on the internet.

Sources, none of which needs an API key:
    weather   Open-Meteo                https://open-meteo.com/
    markets   Yahoo Finance chart API   (unofficial, delayed quotes)
    news      any RSS 2.0 or Atom feeds

The pages are fetched with curl run as the user who ran sudo, never as
root.  Settings come from ~/.config/snahost/news.json (that user's home):

    {"location": {"name": "Toronto", "lat": 43.65, "lon": -79.38},
     "tickers": ["IBM", "^GSPTSE"],
     "feeds": [["NPR", "https://feeds.npr.org/1001/rss.xml"]]}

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
from typing import Callable, Dict, List, Optional, Tuple

from . import __version__

log = logging.getLogger("snahost")

USER_AGENT = "snahost-news/" + __version__
MAX_BYTES = 2_000_000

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
    "refresh": {"weather": 900, "markets": 300, "news": 600},
    "stories": 60,
    "per_feed": 15,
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
         "daily": "weather_code,temperature_2m_max,temperature_2m_min",
         "timezone": "auto", "forecast_days": 4}
    return "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q)


def parse_weather(body: bytes, place: str) -> Weather:
    d = json.loads(body)
    cur, day = d.get("current", {}), d.get("daily", {})
    w = Weather(place=place, temp=cur.get("temperature_2m"),
                code=cur.get("weather_code"), wind=cur.get("wind_speed_10m"))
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


# -- fetching ----------------------------------------------------------------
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
        self.version = 0
        self.lock = threading.Lock()
        self.due = {"weather": 0.0, "markets": 0.0, "news": 0.0}
        self.wake = threading.Event()
        self.stopping = False
        self.thread: Optional[threading.Thread] = None

    @property
    def place(self) -> str:
        return str(self.cfg["location"].get("name", "")).upper()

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
            wait = max(1.0, min(self.due.values()) - self.clock())
            self.wake.wait(min(wait, 60))
            self.wake.clear()
