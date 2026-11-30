# SPDX-License-Identifier: GPL-3.0-or-later
"""NEWS: a world news, weather and markets screen for 3270 terminals,
offered as an application at the USS logon: LOGON APPLID(NEWS).

The screen is drawn with colour and the terminal's box-drawing characters
(Graphic Escape into the APL set) when it has them, and fills a bigger
screen (43x80 and so on) when the BIND allows one.

The half-duplex rules decide how it behaves.  The host may only write
while it holds the direction, and the 3270's keyboard is locked while it
does.  So the screen starts LIVE: snahost keeps the direction, the clock
ticks and new data appears as it arrives.  Attn (Esc on OS/2 CM) hands
the keyboard over: then PF7/PF8 page the headlines, a story number and
ENTER shows that story, PF5 fetches everything again, PF13 goes back to
LIVE, and PF3 logs off.  The data comes from newsfeed.NewsService.
"""
from __future__ import annotations

import logging
import textwrap
import time
from typing import List, Optional, Tuple

from . import ds3270, termapp, vt
from .ds3270 import A_HIGH, A_PROT, IC, RA, SBA, SF, enc_addr, enc_attr
from .newsfeed import WMO, NewsService, Quote, Story

log = logging.getLogger("snahost")

TITLE = "SNAHOST WORLD NEWS SERVICE"
LIVE_MSG = "LIVE: the screen updates by itself. Press Attn to use the keyboard."
KEYS_DASH = ("PF3=Logoff PF5=Refresh PF7/8=Page PF13=Live  "
             "Story number + ENTER to read")
KEYS_STORY = "PF3/ENTER=Back  PF7/8=Previous/next story  PF13=Live"
# TN3270 is always live, so PF13 has nothing to do there
KEYS_DASH_TN = "PF3=Logoff PF5=Refresh PF7/8=Page  Story number + ENTER to read"
KEYS_STORY_TN = "PF3/ENTER=Back  PF7/8=Previous/next story"

# SGR colours on the drawing grid; termapp maps them to 3270 colours
WHITE, GREEN, TURQ, YELLOW, RED, BLUE, PINK = (
    "1;37", "32", "36", "33", "31", "34", "35")
WEATHER_W = 34                       # the weather panel's width


class Canvas:
    """A rows x cols grid of coloured characters (a vt.Terminal written
    with cursor moves and colour codes), turned into 3270 rows by
    termapp.row_stream."""

    def __init__(self, rows: int, cols: int):
        self.rows, self.cols = rows, cols
        self.vt = vt.Terminal(rows, cols)

    def put(self, r: int, c: int, text: str, sgr: str = GREEN) -> None:
        if not (0 <= r < self.rows) or c >= self.cols or not text:
            return
        text = text[:self.cols - c]
        self.vt.feed(("\x1b[%d;%dH\x1b[0;%sm%s\x1b[0m"
                      % (r + 1, c + 1, sgr, text)).encode())

    def right(self, r: int, c_end: int, text: str, sgr: str = GREEN) -> None:
        self.put(r, max(0, c_end - len(text)), text, sgr)

    def box(self, r: int, c: int, h: int, w: int, title: str = "",
            right: str = "", sgr: str = BLUE,
            right_sgr: str = TURQ) -> None:
        if h < 2 or w < 4:
            return
        self.put(r, c, "┌" + "─" * (w - 2) + "┐", sgr)
        for i in range(1, h - 1):
            self.put(r + i, c, "│", sgr)
            self.put(r + i, c + w - 1, "│", sgr)
        self.put(r + h - 1, c, "└" + "─" * (w - 2) + "┘", sgr)
        if title:
            self.put(r, c + 2, " %s " % title[:w - 6], WHITE)
        if right:
            self.right(r, c + w - 2, " %s " % right[:w // 2], right_sgr)


def spark(closes: List[float], width: int = 6) -> str:
    """The last few closes as low, middle and high blocks (the 3270's
    APL set has half and full blocks)."""
    pts = closes[-width:]
    if len(pts) < 2:
        return ""
    lo, hi = min(pts), max(pts)
    if hi == lo:
        return "▄" * len(pts)
    return "".join("▁▄█"[min(2, int((p - lo) / (hi - lo) * 3))] for p in pts)


def money(x: float) -> str:
    return "{:,.2f}".format(x)


class NewsApp:
    """One terminal's NEWS session.  `port` is the LU session (as for
    TermApp): send_3270(stream, cd), has_direction, screen_size,
    alt_screen, caps, clock() and name."""
    xfer = None

    def __init__(self, applid: str, port, service: NewsService,
                 wall=time.time):
        self.applid = applid.upper()
        self.port, self.service, self.wall = port, service, wall
        self.live = True
        self.view: Optional[int] = None      # a story's index, or the dashboard
        self.page = 0
        self.msg = ""
        self.seen = -1
        self.last_sec = -1
        self.need_full = True
        self._layout(24, 80, False)

    @property
    def watching(self) -> bool:
        """LIVE, as the operator console shows it (like the gateway's PF13)."""
        return self.live

    # -- geometry -------------------------------------------------------------
    def _layout(self, rows: int, cols: int, alt: bool) -> None:
        self.rows, self.cols, self.alt = rows, cols, alt
        self.trows = rows - 2                     # the drawing; then status
        self.status_at = self.trows * cols
        self.prompt_at = (rows - 1) * cols
        self.input_sf = self.prompt_at + 5
        self.input_at = self.input_sf + 1
        self.end_sf = rows * cols - 1
        self.erase_cmd = (ds3270.CMD_ERASE_WRITE_ALT if alt
                          else ds3270.CMD_ERASE_WRITE)

    @property
    def use_ge(self) -> bool:
        caps = getattr(self.port, "caps", None)
        return bool(caps is not None and caps.graphic_escape)

    # -- lifecycle --------------------------------------------------------------
    def start(self) -> None:
        rows, cols = getattr(self.port, "screen_size", (24, 80))
        self._layout(rows, cols, bool(getattr(self.port, "alt_screen", False)))
        log.info("%s: NEWS on a %dx%d screen, live", self.port.name, rows, cols)
        self._send(final=False, full=True)

    def close(self) -> None:
        pass                                     # the service is shared

    def tick(self) -> None:
        if not (self.live and self.port.has_direction):
            return
        now = self.wall()
        if self.service.version != self.seen:
            self._send(final=False, full=False)            # new data: all rows
        elif int(now) != self.last_sec:
            self._send(final=False, full=False, rows=[0])  # the clock

    @property
    def duplex(self) -> bool:
        """TN3270: no half-duplex direction, so the screen stays live while
        the keyboard is free, and Attn has nothing to hand over."""
        return bool(getattr(self.port, "full_duplex", False))

    def on_signal(self) -> None:
        """Attn: stop updating and hand over the keyboard."""
        if not self.live or self.duplex:
            return
        log.info("%s: NEWS: Attn, keyboard to the terminal", self.port.name)
        self.live = False
        if self.port.has_direction:
            self._send(final=True, full=False)

    def on_out_of_turn(self) -> None:
        self.need_full = True

    def handle(self, inb: ds3270.Inbound) -> Tuple[None, bool]:
        aid = inb.aid_name
        text = inb.text().strip().upper()
        stories = self._stories()
        self.msg = ""
        if aid == "PF3" or text in ("LOGOFF", "QUIT", "EXIT"):
            if self.view is not None and aid == "PF3":
                self.view = None
            else:
                return None, True
        elif aid == "PF13" or text == "LIVE":
            self.live = True
            self._send(final=self.duplex, full=True)
            return None, False
        elif aid == "PF5" or text == "REFRESH":
            self.service.refresh_soon()
            self.msg = "Fetching the latest weather, markets and news..."
        elif aid in ("PF7", "PF8"):
            step = -1 if aid == "PF7" else 1
            if self.view is not None and stories:
                self.view = (self.view + step) % len(stories)
            else:
                self.page = max(0, min(self._pages() - 1, self.page + step))
        elif aid == "ENTER" and text.isdigit():
            n = int(text)
            if 1 <= n <= len(stories):
                self.view = n - 1
            else:
                self.msg = "There is no story %d." % n
        elif aid == "ENTER" and not text:
            self.view = None
        elif aid == "ENTER":
            self.msg = "Type a story number, or use the PF keys below."
        self._send(final=True, full=True)
        return None, False

    # -- drawing ------------------------------------------------------------------
    def _stories(self) -> List[Story]:
        return list(self.service.news.data or [])

    def _news_rows(self) -> int:
        top = 2 + self._panel_h()
        return max(1, self.trows - top - 2)

    def _pages(self) -> int:
        n = len(self._stories())
        per = self._news_rows()
        return max(1, (n + per - 1) // per)

    def _panel_h(self) -> int:
        quotes = self.service.markets.data or []
        return max(6, min(len(quotes), 10)) + 2

    def _draw(self) -> Canvas:
        cv = Canvas(self.trows, self.cols)
        now = self.wall()
        cv.put(0, 1, TITLE, WHITE)
        cv.right(0, self.cols - 1,
                 time.strftime("%a %d %b %Y  %H:%M:%S %Z",
                               time.localtime(now)).upper(), TURQ)
        if self.view is not None:
            self._draw_story(cv)
        else:
            self._draw_weather(cv)
            self._draw_markets(cv)
            self._draw_news(cv)
        return cv

    def _stale(self, sec) -> str:
        return "STALE" if sec.stale and sec.data is not None else ""

    def _draw_weather(self, cv: Canvas) -> None:
        sec, h = self.service.weather, self._panel_h()
        cv.box(2, 0, h, WEATHER_W, "WEATHER: " + self.service.place,
               self._stale(sec), right_sgr=RED)
        w = sec.data
        if w is None:
            cv.put(4, 2, ("NO DATA: " + sec.error) if sec.error
                   else "LOADING...", RED if sec.error else YELLOW)
            return
        if w.temp is not None:
            cv.put(3, 2, "NOW", WHITE)
            cv.put(3, 8, "%d°C" % round(w.temp), YELLOW)
            cv.put(3, 15, w.sky, GREEN)
        if w.wind is not None:
            cv.put(4, 2, "WIND", WHITE)
            cv.put(4, 8, "%d KM/H" % round(w.wind), GREEN)
        for i, (date, code, hi, lo) in enumerate(w.days[:max(0, h - 5)]):
            day = time.strftime("%a", time.strptime(date, "%Y-%m-%d")).upper()
            r = 6 + i
            cv.put(r, 2, "TODAY" if i == 0 else day, WHITE)
            cv.put(r, 8, "%3d/%-3d" % (round(hi), round(lo)), YELLOW)
            cv.put(r, 15, WMO.get(code, "?")[:WEATHER_W - 17], GREEN)

    def _draw_markets(self, cv: Canvas) -> None:
        sec, h = self.service.markets, self._panel_h()
        c0, w = WEATHER_W, self.cols - WEATHER_W
        cv.box(2, c0, h, w, "MARKETS (DELAYED)", self._stale(sec),
               right_sgr=RED)
        quotes: List[Quote] = sec.data or []
        if not quotes:
            cv.put(4, c0 + 2, ("NO DATA: " + sec.error)[:w - 4] if sec.error
                   else "LOADING...", RED if sec.error else YELLOW)
            return
        for i, q in enumerate(quotes[:h - 2]):
            r, c = 3 + i, c0 + 2
            up = q.change >= 0
            colour = GREEN if up else RED
            cv.put(r, c, q.name[:8], WHITE)
            cv.right(r, c + 19, money(q.price), TURQ)
            cv.right(r, c + 28, "%+.2f" % q.change, colour)
            cv.right(r, c + 36, "%+.2f%%" % q.pct, colour)
            cv.put(r, c + 38, spark(q.closes, max(0, w - 41)), colour)

    def _draw_news(self, cv: Canvas) -> None:
        sec = self.service.news
        top = 2 + self._panel_h()
        h = self.trows - top
        stories = self._stories()
        per = self._news_rows()
        self.page = min(self.page, self._pages() - 1)
        sources = " ".join(dict.fromkeys(s.source for s in stories))
        right = "PAGE %d/%d" % (self.page + 1, self._pages())
        if self._stale(sec):
            right = "STALE  " + right
        cv.box(top, 0, h, self.cols, "HEADLINES" + (": " + sources
                                                     if sources else ""),
               right, right_sgr=RED if sec.stale else TURQ)
        if not stories:
            cv.put(top + 2, 2, ("NO DATA: " + sec.error)[:self.cols - 4]
                   if sec.error else "LOADING...",
                   RED if sec.error else YELLOW)
            return
        first = self.page * per
        for i, s in enumerate(stories[first:first + per]):
            r = top + 1 + i
            n = first + i + 1
            cv.put(r, 2, "%2d" % n, YELLOW)
            cv.put(r, 5, s.source[:6], TURQ)
            when = self._when(s.when)
            width = self.cols - 13 - len(when) - 3
            cv.put(r, 12, s.title[:width], GREEN)
            cv.right(r, self.cols - 2, when, BLUE)

    def _when(self, t: Optional[float]) -> str:
        if not t:
            return ""
        lt, now = time.localtime(t), time.localtime(self.wall())
        if lt[:3] == now[:3]:
            return time.strftime("%H:%M", lt)
        return time.strftime("%d %b", lt).upper()

    def _draw_story(self, cv: Canvas) -> None:
        stories = self._stories()
        if not stories:
            self.view = None
            return self._draw_news(cv)
        self.view = min(self.view, len(stories) - 1)
        s = stories[self.view]
        h, w = self.trows - 2, self.cols
        cv.box(2, 0, h, w, "STORY %d OF %d: %s" % (self.view + 1,
                                                   len(stories), s.source),
               self._when(s.when))
        inner = w - 4
        r = 4
        for line in textwrap.wrap(s.title, inner):
            cv.put(r, 2, line, WHITE)
            r += 1
        r += 1
        last = 2 + h - 2                      # the last row inside the box
        link = textwrap.wrap(s.link, inner) if s.link else []
        room = last - r - (len(link) + 1 if link else 0)
        body = textwrap.wrap(s.summary or "(no summary in the feed)", inner)
        if len(body) > room:
            body = body[:max(0, room)]
            if body:
                body[-1] = body[-1][:inner - 3].rstrip() + "..."
        for line in body:
            cv.put(r, 2, line, GREEN)
            r += 1
        if link:
            r = max(r + 1, last - len(link) + 1)
            for line in link:
                cv.put(r, 2, line, BLUE)
                r += 1

    # -- 3270 output ------------------------------------------------------------
    def _status_text(self) -> str:
        if self.msg:
            return self.msg
        if self.live and not self.duplex:
            return LIVE_MSG
        if self.duplex:
            return KEYS_STORY_TN if self.view is not None else KEYS_DASH_TN
        return KEYS_STORY if self.view is not None else KEYS_DASH

    def _send(self, final: bool, full: bool,
              rows: Optional[List[int]] = None) -> None:
        """Erase/Write (full) or Write.  final hands the keyboard and the
        direction to the terminal; otherwise snahost keeps the direction
        and the keyboard stays locked (LIVE)."""
        full = full or self.need_full
        cv = self._draw()
        self.seen = self.service.version
        self.last_sec = int(self.wall())
        # final: keyboard restore and reset MDT.  TN3270's live updates
        # restore the keyboard too (it is never handed over) but must not
        # reset MDT, or what is being typed would not be sent.
        wcc = 0xC0 | (0x02 if final or self.duplex else 0) | (
            0x01 if final else 0)
        out = bytearray([self.erase_cmd if full else ds3270.CMD_WRITE, wcc])
        for r in (range(self.trows) if full or rows is None else rows):
            out += termapp.row_stream(cv.vt, r, self.use_ge)
        if full:
            out += bytes([SBA]) + enc_addr(self.prompt_at) + bytes(
                [SF, enc_attr(A_PROT | A_HIGH)]) + "===>".encode(ds3270.EBCDIC)
            out += bytes([SBA]) + enc_addr(self.input_sf) + bytes(
                [SF, enc_attr(0)])
            out += bytes([SBA]) + enc_addr(self.end_sf) + bytes(
                [SF, enc_attr(A_PROT)])
        if rows is None:
            text = self._status_text()[:self.cols - 1].ljust(self.cols - 1)
            out += (bytes([SBA]) + enc_addr(self.status_at)
                    + bytes([SF, enc_attr(A_PROT), termapp.SA,
                             termapp.XA_COLOR,
                             termapp.TURQUOISE if not self.live
                             else termapp.YELLOW])
                    + bytes(termapp.to_ebcdic(c) for c in text))
        if final and not full:               # clear what was typed
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes(
                [RA]) + enc_addr(self.end_sf) + b"\x00"
        if final or full:                    # the cursor in the input field
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes([IC])
        self.need_full = False
        self.port.send_3270(bytes(out), cd=final)
