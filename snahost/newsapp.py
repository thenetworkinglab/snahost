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
ENTER shows that story (PF19/PF20 page through it), PF5 fetches
everything again, PF13 goes back to LIVE, and PF3 logs off.  The data
comes from newsfeed.NewsService.

LIVE mode moves, so a CRT doesn't burn in: headlines crawl across the
dashboard, and it takes turns with the WIRE screen, which types out a
random story a few characters at a time, and a big clock.  Left alone
long enough it becomes a screen saver: the screen goes dark but for a
small clock and headline that move every few seconds; Attn wakes it.
Live frames ask for a definite response and the next waits for it, so a
slow line (SDLC at 9600 bit/s) is never sent more than it can carry.
"""
from __future__ import annotations

import logging
import random
import textwrap
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from . import ds3270, termapp, vt
from .ds3270 import A_HIGH, A_PROT, IC, RA, SBA, SF, enc_addr, enc_attr
from .newsfeed import DEFAULTS, WMO, NewsService, Quote, Story

log = logging.getLogger("snahost")

TITLE = "SNAHOST WORLD NEWS SERVICE"
LIVE_MSG = "LIVE: the screen updates by itself. Press Attn to use the keyboard."
KEYS_DASH = ("PF3=Logoff PF5=Refresh PF7/8=Page PF13=Live  "
             "Story number + ENTER to read")
KEYS_STORY = "PF3/ENTER=Back  PF7/8=Prev/next story  PF19/20=Page  PF13=Live"
# TN3270 is always live, so PF13 has nothing to do there
KEYS_DASH_TN = "PF3=Logoff PF5=Refresh PF7/8=Page  Story number + ENTER to read"
KEYS_STORY_TN = "PF3/ENTER=Back  PF7/8=Prev/next story  PF19/20=Page"

# SGR colours on the drawing grid; termapp maps them to 3270 colours
WHITE, GREEN, TURQ, YELLOW, RED, BLUE, PINK = (
    "1;37", "32", "36", "33", "31", "34", "35")
WEATHER_W = 34                       # the weather panel's width
MARKETS_W = 46                       # and the markets', on a wide screen
WIDE = 120          # this many columns or more: a third panel, which shows
SIDES = ("clocks", "network")        # these in turn
SCENES = ("dash", "wire", "clock")
RSP_TIMEOUT = 10.0                   # give up waiting for a frame's response

# big clock digits, 3x5, drawn two cells wide
FONT = {
    "0": ["███", "█ █", "█ █", "█ █", "███"],
    "1": [" █ ", "██ ", " █ ", " █ ", "███"],
    "2": ["███", "  █", "███", "█  ", "███"],
    "3": ["███", "  █", " ██", "  █", "███"],
    "4": ["█ █", "█ █", "███", "  █", "  █"],
    "5": ["███", "█  ", "███", "  █", "███"],
    "6": ["███", "█  ", "███", "█ █", "███"],
    "7": ["███", "  █", "  █", "  █", "  █"],
    "8": ["███", "█ █", "███", "█ █", "███"],
    "9": ["███", "█ █", "███", "  █", "███"],
    ":": [" ", "█", " ", "█", " "],
}


def big(text: str) -> List[str]:
    """Five rows of block characters for text (digits and colons)."""
    rows = [""] * 5
    for i, ch in enumerate(text):
        glyph = FONT.get(ch, [" "] * 5)
        for r in range(5):
            rows[r] += ("  " if i else "") + "".join(c * 2 for c in glyph[r])
    return rows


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
    TermApp): send_3270(stream, cd, on_done), has_direction, screen_size,
    alt_screen, caps, clock() and name."""
    xfer = None

    def __init__(self, applid: str, port, service: NewsService,
                 wall=time.time):
        self.applid = applid.upper()
        self.port, self.service, self.wall = port, service, wall
        self.live = True
        self.view: Optional[int] = None      # a story's index, or the dashboard
        self.story_page = 0
        self.page = 0
        self.msg = ""
        self.need_full = True
        self.rng = random.Random()
        # LIVE mode's screens
        self.scene = "dash"
        self.rot_i = 0
        self.scene_at = self.touched = self.crawl_t0 = self._now()
        self.wire: Optional[dict] = None
        self.recent: List[str] = []           # links lately on the wire
        self.saver_at = (0, 0)
        self.saver_moved = -1e9
        self.saver_story = 0
        # what the terminal shows now, row by row, so a frame sends only
        # the rows that changed
        self.sent: Dict[int, bytes] = {}
        self.sent_status: Optional[Tuple[str, bool]] = None
        self.sent_prompt: Optional[bool] = None
        self.inflight = False
        self.inflight_at = 0.0
        self.pending_final = False
        self.next_frame = 0.0
        self._layout(24, 80, False)

    @property
    def watching(self) -> bool:
        """LIVE, as the operator console shows it (like the gateway's PF13)."""
        return self.live

    def opt(self, key: str):
        d = self.service.cfg.get("display") or {}
        return d.get(key, DEFAULTS["display"][key])

    def _now(self) -> float:
        clock = getattr(self.port, "clock", None)
        return clock() if callable(clock) else time.monotonic()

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
        self._go_live()
        self._send(final=False, full=True)

    def close(self) -> None:
        pass                                     # the service is shared

    def tick(self) -> None:
        if not (self.live and self.port.has_direction):
            return
        now = self._now()
        if self.inflight:
            if now - self.inflight_at < RSP_TIMEOUT:
                return
            log.warning("%s: NEWS: no response to a live frame in %.0f s; "
                        "carrying on", self.port.name, RSP_TIMEOUT)
            self.inflight = False
        if now < self.next_frame:
            return
        self.next_frame = now + max(0.05, float(self.opt("frame")))
        self._advance(now)
        self._send(final=False, full=False, paced=True)

    @property
    def duplex(self) -> bool:
        """TN3270: no half-duplex direction, so the screen stays live while
        the keyboard is free, and Attn has nothing to hand over."""
        return bool(getattr(self.port, "full_duplex", False))

    def on_signal(self) -> None:
        """Attn: wake the screen saver, or stop updating and hand over the
        keyboard (showing the story the wire screen was typing)."""
        if not self.live or self.duplex:
            return
        if self.scene == "saver":
            log.info("%s: NEWS: Attn, screen saver off", self.port.name)
            self._go_live()
            return
        log.info("%s: NEWS: Attn, keyboard to the terminal", self.port.name)
        self.live = False
        if self.scene == "wire" and self.wire is not None:
            self.view, self.story_page = self.wire["index"], 0
        if self.inflight:
            self.pending_final = True          # after that frame's response
        elif self.port.has_direction:
            self._send(final=True, full=True)

    def on_out_of_turn(self) -> None:
        self.need_full = True

    def _frame_done(self, rsp=None) -> None:
        self.inflight = False
        if self.pending_final:
            self.pending_final = False
            if not self.live and self.port.has_direction:
                self._send(final=True, full=True)

    def handle(self, inb: ds3270.Inbound) -> Tuple[None, bool]:
        aid = inb.aid_name
        text = inb.text().strip().upper()
        stories = self._stories()
        self.msg = ""
        self.touched = self._now()
        if self.scene == "saver":
            self._go_live()
        if aid == "PF3" or text in ("LOGOFF", "QUIT", "EXIT"):
            if self.view is not None and aid == "PF3":
                self.view = None
            else:
                return None, True
        elif aid == "PF13" or text == "LIVE":
            self.view = None
            self._go_live()
            self._send(final=self.duplex, full=True)
            return None, False
        elif aid == "PF5" or text == "REFRESH":
            self.service.refresh_soon()
            self.msg = "Fetching the latest weather, markets and news..."
        elif aid in ("PF7", "PF8"):
            step = -1 if aid == "PF7" else 1
            if self.view is not None and stories:
                self.view = (self.view + step) % len(stories)
                self.story_page = 0
            else:
                self.page = max(0, min(self._pages() - 1, self.page + step))
        elif aid in ("PF19", "PF20") and self.view is not None:
            step = -1 if aid == "PF19" else 1
            self.story_page = max(0, self.story_page + step)
        elif aid == "ENTER" and text.isdigit():
            n = int(text)
            if 1 <= n <= len(stories):
                self.view, self.story_page = n - 1, 0
            else:
                self.msg = "There is no story %d." % n
        elif aid == "ENTER" and not text:
            self.view = None
        elif aid == "ENTER":
            self.msg = "Type a story number, or use the PF keys below."
        if self.view is not None and stories:
            self.service.want_article(stories[min(self.view,
                                                  len(stories) - 1)])
        self._send(final=True, full=True)
        return None, False

    # -- LIVE mode's screens --------------------------------------------------------
    def _rotation(self) -> List[str]:
        rot = [x for x in (self.opt("rotation") or []) if x in SCENES]
        return rot or ["dash"]

    def _go_live(self) -> None:
        self.live = True
        self.touched = self._now()
        self.rot_i = 0
        self._start_scene(self._rotation()[0], self.touched)

    def _start_scene(self, name: str, now: float) -> None:
        if name == "wire" and not self._pick_wire(now):
            name = "dash"
        if name == "dash" and self.scene != "dash":
            self.crawl_t0 = now
        self.scene, self.scene_at = name, now
        if name != "wire":
            self.wire = None

    def _advance(self, now: float) -> None:
        """Move LIVE mode along: the screen saver after saver_minutes
        untouched, otherwise the next screen in the rotation when this
        one is done."""
        idle = float(self.opt("saver_minutes")) * 60
        if self.scene != "saver" and idle > 0 and now - self.touched >= idle \
                and not (self.duplex and self.view is not None):
            log.info("%s: NEWS: screen saver on", self.port.name)
            self.scene, self.scene_at, self.wire = "saver", now, None
            self.view = None
            self.saver_moved = -1e9
        if self.scene == "saver":
            if now - self.saver_moved >= float(self.opt("saver_move")):
                self.saver_moved = now
                self._move_saver()
            return
        if self.duplex and self.view is not None:
            return                             # reading a story: stay put
        if self._scene_done(now):
            rot = self._rotation()
            self.rot_i = (self.rot_i + 1) % len(rot)
            self._start_scene(rot[self.rot_i], now)

    def _scene_done(self, now: float) -> bool:
        t = now - self.scene_at
        if self.scene == "dash":
            return t >= float(self.opt("dash_secs"))
        if self.scene == "clock":
            return t >= float(self.opt("clock_secs"))
        if self.scene == "wire":
            w = self.wire
            if w is None:
                return True
            typed = self._typed(now)
            page_len = w["lens"][w["page"]]
            if typed < page_len:
                return False
            done_at = w["page_at"] + page_len / self._cps()
            if now - done_at < float(self.opt("page_hold")):
                return False
            if w["page"] + 1 < len(w["pages"]):
                w["page"] += 1
                w["page_at"] = now
                return False
            return True
        return True

    def _cps(self) -> float:
        return max(1.0, float(self.opt("type_cps")))

    def _typed(self, now: float) -> int:
        w = self.wire
        return int((now - w["page_at"]) * self._cps()) if w else 0

    # -- the wire screen ----------------------------------------------------------
    def _wire_box(self) -> Tuple[int, int]:
        """(first row inside the box, rows inside it)."""
        return 3, self.trows - 2 - 2

    def _pick_wire(self, now: float) -> bool:
        """Choose a story for the wire: one whose full text is in, if any,
        not shown lately; lay it out in pages."""
        stories = self._stories()
        if not stories:
            return False
        idx = list(range(len(stories)))
        fresh = [i for i in idx if stories[i].link not in self.recent] or idx
        full = [i for i in fresh if self.service.has_article(stories[i])]
        some = [i for i in fresh if self.service.text_for(stories[i])]
        i = self.rng.choice(full or some or fresh)
        s = stories[i]
        self.recent = (self.recent + [s.link])[-max(1, len(stories) // 2):]
        for nxt in self.rng.sample(fresh, min(2, len(fresh))):
            self.service.want_article(stories[nxt])     # for next time
        inner = self.cols - 4
        top, h = self._wire_box()
        title = textwrap.wrap(s.title, inner)[:3]
        room = max(1, h - len(title) - 1)
        body: List[str] = []
        for para in (self.service.text_for(s) or
                     "(no text in the feed)").split("\n\n"):
            if body:
                body.append("")
            body += textwrap.wrap(para, inner) or [""]
        pages = [body[k:k + room] for k in range(0, len(body), room)]
        maxp = max(1, int(self.opt("wire_pages")))
        more = len(pages) > maxp
        pages = pages[:maxp]
        if more and pages[-1]:
            last = pages[-1][-1]
            pages[-1][-1] = last[:inner - 3].rstrip() + "..."
        self.wire = {"index": i, "story": s, "title": title, "pages": pages,
                     "lens": [sum(len(x) + 1 for x in p) for p in pages],
                     "page": 0, "page_at": now, "more": more}
        log.info("%s: NEWS wire: story %d (%s), %d page(s)", self.port.name,
                 i + 1, s.source, len(pages))
        return True

    def _draw_wire(self, cv: Canvas, now: float) -> None:
        w = self.wire
        s = w["story"]
        top, h = self._wire_box()
        npages = len(w["pages"])
        right = self._when(s.when)
        if npages > 1:
            right = ("PAGE %d/%d  " % (w["page"] + 1, npages)) + right
        cv.box(2, 0, h + 2, self.cols, "WIRE: " + s.source, right)
        r = top
        for line in w["title"]:
            cv.put(r, 2, line, WHITE)
            r += 1
        r += 1
        left = self._typed(now)
        lines = w["pages"][w["page"]]
        for k, line in enumerate(lines):
            if left <= 0:
                break
            shown = line[:left]
            cv.put(r, 2, shown, GREEN)
            left -= len(line) + 1
            if left < 0 and len(shown) < self.cols - 4:
                cv.put(r, 2 + len(shown), "▌", TURQ)       # the print head
            r += 1
        foot = " STORY %d%s " % (w["index"] + 1,
                                 ": MORE WITH ATTN" if w["more"] else "")
        cv.right(top + h, self.cols - 2, foot, TURQ)

    # -- the big clock -------------------------------------------------------------
    def _draw_clock(self, cv: Canvas) -> None:
        now = time.localtime(self.wall())
        rows = big(time.strftime("%H:%M", now))
        r0 = max(2, (self.trows - 11) // 2 + 1)
        c0 = max(0, (self.cols - len(rows[0])) // 2)
        for i, line in enumerate(rows):
            cv.put(r0 + i, c0, line, YELLOW)
        date = time.strftime("%A %d %B %Y", now).upper()
        cv.put(r0 + 7, max(0, (self.cols - len(date)) // 2), date, WHITE)
        wx = self._weather_line()
        if wx:
            cv.put(r0 + 9, max(0, (self.cols - len(wx)) // 2), wx, TURQ)

    def _weather_line(self) -> str:
        w = self.service.weather.data
        if w is None or w.temp is None:
            return ""
        return "%s  %d°C  %s" % (self.service.place, round(w.temp), w.sky)

    # -- the screen saver ------------------------------------------------------------
    def _saver_lines(self) -> List[Tuple[str, str]]:
        now = time.localtime(self.wall())
        out = [(time.strftime("%H:%M  %a %d %b", now).upper(), TURQ)]
        wx = self._weather_line()
        if wx:
            out.append((wx, BLUE))
        stories = self._stories()
        if stories:
            s = stories[self.saver_story % len(stories)]
            out.append(((s.source + ": " + s.title)[:min(60, self.cols - 2)],
                        BLUE))
        return out

    def _move_saver(self) -> None:
        stories = self._stories()
        if stories:
            self.saver_story = self.rng.randrange(len(stories))
        lines = self._saver_lines()
        w = max(len(t) for t, _ in lines)
        self.saver_at = (self.rng.randrange(max(1, self.trows - len(lines))),
                         self.rng.randrange(max(1, self.cols - w)))

    def _draw_saver(self, cv: Canvas) -> None:
        r, c = self.saver_at
        for i, (text, sgr) in enumerate(self._saver_lines()):
            cv.put(r + i, c, text, sgr)

    # -- the headline crawl ------------------------------------------------------------
    def _draw_crawl(self, cv: Canvas, now: float) -> None:
        cps = float(self.opt("crawl_cps"))
        stories = self._stories()
        if cps <= 0 or not stories:
            return
        tape: List[Tuple[str, str]] = []
        for s in stories[:20]:
            tape += [(" ◆ ", YELLOW), (s.source + ": ", TURQ), (s.title, GREEN)]
        total = sum(len(t) for t, _ in tape)
        pos = int((now - self.crawl_t0) * cps) % total
        # the visible window, cols wide, starting pos characters in
        col, skip = 0, pos
        k = 0
        while col < self.cols:
            text, sgr = tape[k % len(tape)]
            k += 1
            if skip >= len(text):
                skip -= len(text)
                continue
            piece = text[skip:][:self.cols - col]
            skip = 0
            cv.put(1, col, piece, sgr)
            col += len(piece)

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
        now = self._now()
        scene = self.scene if self.live else "dash"
        if scene == "saver":
            self._draw_saver(cv)
            return cv
        cv.put(0, 1, TITLE, WHITE)
        cv.right(0, self.cols - 1,
                 time.strftime("%a %d %b %Y  %H:%M:%S %Z",
                               time.localtime(self.wall())).upper(), TURQ)
        if self.view is not None:
            self._draw_story(cv)
        elif scene == "wire" and self.wire is not None:
            self._draw_wire(cv, now)
        elif scene == "clock":
            self._draw_clock(cv)
        else:
            self._draw_crawl(cv, now)
            self._draw_weather(cv)
            self._draw_markets(cv)
            if self.cols >= WIDE:
                self._draw_side(cv, now)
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

    def _markets_w(self) -> int:
        return MARKETS_W if self.cols >= WIDE else self.cols - WEATHER_W

    # -- the third panel, on a wide screen ----------------------------------------
    def _side(self, now: float) -> str:
        secs = max(1.0, float(self.opt("side_secs")))
        return SIDES[int(now // secs) % len(SIDES)]

    def _draw_side(self, cv: Canvas, now: float) -> None:
        c0 = WEATHER_W + MARKETS_W
        w, h = self.cols - c0, self._panel_h()
        if self._side(now) == "clocks":
            self._draw_clocks(cv, c0, w, h)
        else:
            self._draw_network(cv, c0, w, h)

    def _clock_list(self) -> List[Tuple[str, str]]:
        """(name, zone): the weather's place first, then the configured
        cities."""
        out = []
        wx = self.service.weather.data
        if wx is not None and wx.tz:
            out.append((self.service.place, wx.tz))
        for item in self.service.cfg.get("clocks") or []:
            try:
                name, zone = item
                out.append((str(name).upper(), str(zone)))
            except (TypeError, ValueError):
                continue
        return out

    @staticmethod
    def _zone(zone: str):
        try:
            return ZoneInfo(zone)
        except Exception:                            # noqa: BLE001
            return None

    def _draw_clocks(self, cv: Canvas, c0: int, w: int, h: int) -> None:
        cv.box(2, c0, h, w, "WORLD CLOCKS")
        inner = h - 2
        col_w = (w - 4) // 2
        name_w = col_w - 11                   # "NAME  HH:MM DDD" and a gap
        slots = max(0, inner - 2) * 2         # leave a gap and the sun line
        wall = self.wall()
        shown = 0
        for name, zone in self._clock_list():
            if shown >= slots:
                break
            tz = self._zone(zone)
            if tz is None:
                continue
            t = datetime.fromtimestamp(wall, tz)
            if len(name) > name_w:
                cut = name.rfind(" ", 0, name_w + 1)
                name = name[:cut if cut > 0 else name_w]
            r = 3 + shown // 2
            c = c0 + 2 + (shown % 2) * (col_w + 1)
            day = 6 <= t.hour < 18
            cv.put(r, c, name, WHITE)
            cv.put(r, c + name_w + 1, t.strftime("%H:%M"),
                   YELLOW if day else BLUE)
            cv.put(r, c + name_w + 7, t.strftime("%a").upper(), TURQ)
            shown += 1
        wx = self.service.weather.data
        if wx is not None and wx.sun:
            rise, sets = wx.sun
            try:
                mins = ((int(sets[:2]) * 60 + int(sets[3:]))
                        - (int(rise[:2]) * 60 + int(rise[3:])))
            except ValueError:
                mins = -1
            r = 2 + inner
            cv.put(r, c0 + 2, "SUNRISE", WHITE)
            cv.put(r, c0 + 10, rise, YELLOW)
            cv.put(r, c0 + 17, "SUNSET", WHITE)
            cv.put(r, c0 + 24, sets, YELLOW)
            if mins > 0:
                cv.put(r, c0 + 31, "DAYLIGHT", WHITE)
                cv.put(r, c0 + 40, "%d:%02d" % divmod(mins, 60), YELLOW)
        elif shown == 0:
            cv.put(3, c0 + 2, "LOADING...", YELLOW)

    def _host(self):
        """The Host this terminal is on: a TN3270 connection has it, an
        SNA LU's is its PU's."""
        return (getattr(self.port, "host", None)
                or getattr(getattr(self.port, "pu", None), "host", None))

    def _network_lines(self) -> List[List[Tuple[int, str, str]]]:
        """One list of (column, text, colour) per line: each PU and its
        LUs in session, then the TN3270 connections."""
        host = self._host()
        if host is None:
            return []
        lines = []
        for pu in list(host.pus.values()):
            xid = getattr(pu, "peer_xid", b"") or b""
            kind = ("T2.1" if xid and xid[0] >> 4 == 3
                    else "PU 2.0" if xid[:1] == b"\x02" else "")
            up = pu.state == "ACTIVE"
            lines.append([(0, pu.name, WHITE),
                          (13, pu.state, GREEN if up else YELLOW),
                          (24, kind, TURQ)])
            for lu in list(pu.lus.values()):
                if lu.state != "DATA":
                    continue
                lines.append([(2, lu.name, WHITE), (13, lu.applid, TURQ),
                              (24, "%dx%d" % lu.screen_size, GREEN)])
        tn = getattr(host, "tn", None)
        sessions = list(getattr(tn, "sessions", None) or [])
        if tn is not None:
            lines.append([(0, "TN3270", WHITE),
                          (13, "PORT %d" % tn.port, GREEN),
                          (24, "%d SESSION%s" % (len(sessions),
                                                 "" if len(sessions) == 1
                                                 else "S"), TURQ)])
            for s in sessions:
                lines.append([(2, s.name, WHITE),
                              (13, s.applid or "USS", TURQ),
                              (24, "%dx%d" % s.screen_size, GREEN)])
        return lines

    def _draw_network(self, cv: Canvas, c0: int, w: int, h: int) -> None:
        cv.box(2, c0, h, w, "NETWORK")
        host = self._host()
        inner = h - 2
        lines = self._network_lines()
        room = inner - 1                       # the last row: the counters
        if not lines:
            lines = [[(0, "NO LINKS YET", YELLOW)]]
        if len(lines) > room:
            more = len(lines) - (room - 1)
            lines = lines[:room - 1] + [[(2, "+%d MORE" % more, YELLOW)]]
        for i, line in enumerate(lines):
            for col, text, sgr in line:
                cv.put(3 + i, c0 + 2 + col, str(text)[:w - 4 - col], sgr)
        if host is not None and (host.frames_in or host.frames_out):
            cv.put(2 + inner, c0 + 2,
                   ("FRAMES IN %s OUT %s  PIUS IN %s OUT %s" % tuple(
                       "{:,}".format(n) for n in (
                           host.frames_in, host.frames_out,
                           host.pius_in, host.pius_out)))[:w - 4], BLUE)

    def _draw_markets(self, cv: Canvas) -> None:
        sec, h = self.service.markets, self._panel_h()
        c0, w = WEATHER_W, self._markets_w()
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
            cv.put(r, c + 38, spark(q.closes, max(0, w - 42)), colour)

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
        inner = w - 4
        title = textwrap.wrap(s.title, inner)
        last = 2 + h - 2                      # the last row inside the box
        link = textwrap.wrap(s.link, inner) if s.link else []
        room = max(1, last - (4 + len(title) + 1) + 1
                   - (len(link) + 1 if link else 0))
        body: List[str] = []
        text = self.service.text_for(s) or "(no summary in the feed)"
        for para in text.split("\n\n"):
            if body:
                body.append("")
            body += textwrap.wrap(para, inner) or [""]
        pages = max(1, (len(body) + room - 1) // room)
        self.story_page = min(self.story_page, pages - 1)
        right = self._when(s.when)
        if pages > 1:
            right = "PAGE %d/%d  %s" % (self.story_page + 1, pages, right)
        cv.box(2, 0, h, w, "STORY %d OF %d: %s" % (self.view + 1,
                                                   len(stories), s.source),
               right)
        r = 4
        for line in title:
            cv.put(r, 2, line, WHITE)
            r += 1
        r += 1
        for line in body[self.story_page * room:(self.story_page + 1) * room]:
            cv.put(r, 2, line, GREEN)
            r += 1
        if link:
            r = max(r + 1, last - len(link) + 1)
            for line in link:
                cv.put(r, 2, line, BLUE)
                r += 1

    # -- 3270 output ------------------------------------------------------------
    def _status_text(self) -> str:
        if self.live and self.scene == "saver":
            return ""
        if self.msg:
            return self.msg
        if self.live and not self.duplex:
            if self.scene == "wire" and self.wire is not None:
                return ("LIVE: story %d. Press Attn to read it with the "
                        "keyboard." % (self.wire["index"] + 1))
            return LIVE_MSG
        if self.duplex:
            return KEYS_STORY_TN if self.view is not None else KEYS_DASH_TN
        return KEYS_STORY if self.view is not None else KEYS_DASH

    def _show_prompt(self) -> bool:
        """The ===> prompt, only when typing is possible (not while the
        host holds the keyboard, nor on the screen saver)."""
        if self.live and self.scene == "saver":
            return False
        return self.duplex or not self.live

    def _send(self, final: bool, full: bool, paced: bool = False) -> None:
        """Erase/Write (full) or Write of the rows that changed.  final
        hands the keyboard and the direction to the terminal; otherwise
        snahost keeps the direction and the keyboard stays locked (LIVE).
        paced: a LIVE frame, sent with a definite response; the next one
        waits for it."""
        full = full or self.need_full
        cv = self._draw()
        # final: keyboard restore and reset MDT.  TN3270's live updates
        # restore the keyboard too (it is never handed over) but must not
        # reset MDT, or what is being typed would not be sent.
        wcc = 0xC0 | (0x02 if final or self.duplex else 0) | (
            0x01 if final else 0)
        out = bytearray([self.erase_cmd if full else ds3270.CMD_WRITE, wcc])
        if full:
            self.sent, self.sent_status, self.sent_prompt = {}, None, None
        n = len(out)
        for r in range(self.trows):
            rs = termapp.row_stream(cv.vt, r, self.use_ge)
            if full or self.sent.get(r) != rs:
                out += rs
                self.sent[r] = rs
        prompt = self._show_prompt()
        if full:
            out += bytes([SBA]) + enc_addr(self.prompt_at) + bytes(
                [SF, enc_attr(A_PROT | A_HIGH)])
            out += ("===>" if prompt else "    ").encode(ds3270.EBCDIC)
            out += bytes([SBA]) + enc_addr(self.input_sf) + bytes(
                [SF, enc_attr(0)])
            out += bytes([SBA]) + enc_addr(self.end_sf) + bytes(
                [SF, enc_attr(A_PROT)])
        elif prompt != self.sent_prompt:
            out += bytes([SBA]) + enc_addr(self.prompt_at + 1) + (
                "===>" if prompt else "    ").encode(ds3270.EBCDIC)
        self.sent_prompt = prompt
        status = (self._status_text(), self.live)
        if full or final or status != self.sent_status:
            text = status[0][:self.cols - 1].ljust(self.cols - 1)
            out += (bytes([SBA]) + enc_addr(self.status_at)
                    + bytes([SF, enc_attr(A_PROT), termapp.SA,
                             termapp.XA_COLOR,
                             termapp.TURQUOISE if not self.live
                             else termapp.YELLOW])
                    + bytes(termapp.to_ebcdic(c) for c in text))
            self.sent_status = status
        if final and not full:               # clear what was typed
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes(
                [RA]) + enc_addr(self.end_sf) + b"\x00"
        if final or full:                    # the cursor in the input field
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes([IC])
        self.need_full = False
        if paced and len(out) == n and not full:
            return                           # nothing changed
        if paced:
            self.inflight, self.inflight_at = True, self._now()
            self.port.send_3270(bytes(out), cd=False,
                                on_done=self._frame_done)
        else:
            self.port.send_3270(bytes(out), cd=final)
