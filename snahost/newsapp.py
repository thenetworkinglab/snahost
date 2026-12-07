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

LIVE mode moves, so a screen doesn't burn in: headlines crawl across the
dashboard, and it takes turns with the WIRE screen, which types out a
random story a few characters at a time, and a big clock.  Each time the
dashboard comes back, its boxes move one place round the screen,
clockwise: across the top, down the right side (the headlines two lines
each beside them), across the bottom, down the left; the title bar goes
to the bottom for the second half of the round.  With the boxes kept
at the top instead, left alone long enough it becomes a screen saver:
the screen goes dark but for a small clock and headline that move every
few seconds; Attn wakes it.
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
SIDES = ("clocks", "network")        # what the third panel can show
SCENES = ("dash", "wire", "clock")
ORBIT = ("top", "right", "bottom", "left")    # where the boxes go, in turn
COLUMN_W = 46                         # the boxes' column at the side (wide)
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


def wrap_lines(text: str, w1: int, w2: int, n: int) -> List[str]:
    """text in at most n lines, the first w1 wide and the rest w2, broken
    between words; what doesn't fit ends in "..."."""
    out: List[str] = []
    rest = text.strip()
    while rest and len(out) < max(1, n):
        w = max(1, w1 if not out else w2)
        if len(rest) <= w:
            out.append(rest)
            break
        if len(out) == n - 1:                   # the last line
            out.append(rest[:max(0, w - 3)].rstrip() + "...")
            break
        cut = rest.rfind(" ", 0, w + 1)
        if cut <= 0:
            cut = w
        out.append(rest[:cut].rstrip())
        rest = rest[cut:].strip()
    return out


def two_lines(text: str, w1: int, w2: int) -> Tuple[str, str]:
    """text in a line of w1 and one of w2 (see wrap_lines)."""
    lines = wrap_lines(text, w1, w2, 2) + ["", ""]
    return lines[0], lines[1]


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
        self.orbit_i = 0                      # ORBIT: where the boxes are
        self.scene_at = self.touched = self.crawl_t0 = self._now()
        self.wire: Optional[dict] = None
        self.recent: List[str] = []           # links lately on the wire
        self.saver_at = (0, 0)
        self.saver_moved = -1e9
        self.saver_story = 0
        # what the terminal shows now, row by row, so a frame sends only
        # the rows that changed
        self.sent: Dict[int, bytes] = {}
        self.sent_status: Optional[Tuple[str, bool, bool]] = None
        self.sent_prompt: Optional[bool] = None
        self.inflight = False
        self.inflight_at = 0.0
        self.pending_final = False
        self.next_frame = 0.0
        self.slow_logged = False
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
        """A live frame's response: rest "rest" times as long as the
        terminal took to answer it (drawing it, mostly) before the next,
        so a slow one isn't kept busy all the time and stays usable."""
        self.inflight = False
        now = self._now()
        took = max(0.0, now - self.inflight_at)
        rest = max(0.0, float(self.opt("rest")))
        self.next_frame = max(self.next_frame, now + took * rest)
        if took > float(self.opt("frame")) and not self.slow_logged:
            self.slow_logged = True
            log.info("%s: NEWS: a frame took %.2f s to answer; pacing "
                     "frames to this terminal's speed", self.port.name, took)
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
        self.orbit_i = 0
        self._start_scene(self._rotation()[0], self.touched, move=False)

    def _start_scene(self, name: str, now: float, move: bool = True) -> None:
        if name == "wire" and not self._pick_wire(now):
            name = "dash"
        if name == "dash" and move and self.opt("orbit"):
            self.orbit_i = (self.orbit_i + 1) % len(ORBIT)
            log.debug("%s: NEWS: boxes to the %s", self.port.name,
                      ORBIT[self.orbit_i])
        if name == "dash" and move:
            self._turn_pane(now)
        if name == "dash" and self.scene != "dash":
            self.crawl_t0 = now
        self.scene, self.scene_at = name, now
        if name != "wire":
            self.wire = None

    def _turn_pane(self, now: float) -> None:
        """Headlines and posts take turns in the pane: the first page of
        the other each time the dashboard comes back (unless someone has
        just been paging on a TN3270 screen)."""
        pages = self._page_list()
        posts = [k for k, p in enumerate(pages) if p[2] == "post"]
        if not posts or (self.duplex and now - self.touched
                         < float(self.opt("dash_secs"))):
            return
        on_posts = pages[min(self.page, len(pages) - 1)][2] == "post"
        self.page = 0 if on_posts else posts[0]

    def _advance(self, now: float) -> None:
        """Move LIVE mode along: the screen saver after saver_minutes
        untouched (unless the boxes go round, which is enough to keep
        the screen from burning in), otherwise the next screen in the
        rotation when this one is done."""
        idle = 0 if self.opt("orbit") else float(self.opt("saver_minutes")) * 60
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
        return (1 if self._title_bottom() else 3), self.trows - 2 - 2

    def _pick_wire(self, now: float) -> bool:
        """Choose a story for the wire: one whose full text is in, if any,
        not shown lately; lay it out in pages."""
        stories = self._headlines()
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
        cv.box(top - 1, 0, h + 2, self.cols, "WIRE: " + s.source, right)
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
        stories = self._headlines()
        if stories:
            s = stories[self.saver_story % len(stories)]
            out.append(((s.source + ": " + s.title)[:min(60, self.cols - 2)],
                        BLUE))
        return out

    def _move_saver(self) -> None:
        stories = self._headlines()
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
    def _draw_crawl(self, cv: Canvas, now: float, row: int) -> None:
        cps = float(self.opt("crawl_cps"))
        stories = self._headlines()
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
            cv.put(row, col, piece, sgr)
            col += len(piece)

    # -- drawing ------------------------------------------------------------------
    def _headlines(self) -> List[Story]:
        return list(self.service.news.data or [])

    def _posts(self) -> List[Story]:
        return list(self.service.social.data or [])

    def _stories(self) -> List[Story]:
        """Everything with a number: the headlines, then the posts."""
        return self._headlines() + self._posts()

    def _news_rows(self) -> int:
        """Stories on a page of headlines."""
        _, _, (_, _, h, _), two = self._dash_layout()
        return max(1, (h - 2) // (2 if two else 1))

    def _page_list(self) -> List[Tuple[int, int, str]]:
        """The pane's pages: (first story's index, how many, "news" or
        "post"), the headlines' pages first; posts take two lines each."""
        nh = len(self._headlines())
        per = self._news_rows()
        _, _, (_, _, h, w), _ = self._dash_layout()
        pages = [(k, min(per, nh - k), "news") for k in range(0, nh, per)]
        pages = pages or [(0, 0, "news")]
        # posts: as many as fit, each as tall as its text
        room, start, used = max(1, h - 2), 0, 0
        posts = self._posts()
        for i, p in enumerate(posts):
            tall = len(self._post_lines(p, w, room))
            if used and used + tall > room:
                pages.append((nh + start, i - start, "post"))
                start, used = i, 0
            used += tall
        if posts:
            pages.append((nh + start, len(posts) - start, "post"))
        return pages

    def _pages(self) -> int:
        return len(self._page_list())

    def _panel_h(self) -> int:
        quotes = self.service.markets.data or []
        return max(6, min(len(quotes), 10)) + 2

    # -- where things go: the boxes move round the screen ----------------------
    def _pos(self) -> str:
        """Where the boxes are: they move only in LIVE mode, and a story
        or the keyboard brings them back to the top."""
        if self.live and self.view is None and self.opt("orbit"):
            return ORBIT[self.orbit_i]
        return "top"

    def _title_bottom(self) -> bool:
        """The title bar (and the crawl) at the bottom: for the second half
        of the round, so it doesn't stay in one place either."""
        return self._pos() in ("bottom", "left")

    def _dash_layout(self):
        """(panels (r, c, h, w), "row" or "column", headlines (r, c, h, w),
        two lines per story) for where the boxes are now."""
        pos = self._pos()
        r0, h = (0 if self._title_bottom() else 2), self.trows - 2
        if pos in ("top", "bottom"):
            ph = self._panel_h()
            if pos == "top":
                return ((r0, 0, ph, self.cols), "row",
                        (r0 + ph, 0, h - ph, self.cols), False)
            return ((r0 + h - ph, 0, ph, self.cols), "row",
                    (r0, 0, h - ph, self.cols), False)
        sw = COLUMN_W if self.cols >= WIDE else WEATHER_W
        if pos == "right":
            return ((r0, self.cols - sw, h, sw), "column",
                    (r0, 0, h, self.cols - sw), True)
        return ((r0, 0, h, sw), "column", (r0, sw, h, self.cols - sw), True)

    def _draw(self) -> Canvas:
        cv = Canvas(self.trows, self.cols)
        now = self._now()
        scene = self.scene if self.live else "dash"
        if scene == "saver":
            self._draw_saver(cv)
            return cv
        bottom = self._title_bottom()
        title_row = self.trows - 1 if bottom else 0
        cv.put(title_row, 1, TITLE, WHITE)
        cv.right(title_row, self.cols - 1,
                 time.strftime("%a %d %b %Y  %H:%M:%S %Z",
                               time.localtime(self.wall())).upper(), TURQ)
        if self.view is not None:
            self._draw_story(cv)
        elif scene == "wire" and self.wire is not None:
            self._draw_wire(cv, now)
        elif scene == "clock":
            self._draw_clock(cv)
        else:
            self._draw_crawl(cv, now, self.trows - 2 if bottom else 1)
            panels, how, news, two = self._dash_layout()
            self._draw_panels(cv, now, panels, how)
            self._draw_news(cv, news, two)
        return cv

    def _draw_panels(self, cv: Canvas, now: float, rect, how: str) -> None:
        """Weather, markets and (on a wide screen) the third panel: side by
        side in a row, or stacked in a column."""
        r, c, h, w = rect
        wide = self.cols >= WIDE
        if how == "row":
            self._draw_weather(cv, r, c, h, WEATHER_W)
            mw = MARKETS_W if wide else w - WEATHER_W
            self._draw_markets(cv, r, c + WEATHER_W, h, mw)
            if wide:
                c0 = c + WEATHER_W + MARKETS_W
                self._draw_side(cv, now, r, c0, h, w - (c0 - c))
            return
        # weather and markets as tall as they need, the third panel below
        # them in what's left, if that's enough for it
        mh = self._panel_h()
        x = self.service.weather.data
        days = len(x.days) if x is not None else 4
        want = max(6, min(12, 5 + days))      # the weather's own height
        if h - mh - want >= 6:                # room for the third panel
            wh, sh = want, h - mh - want
        else:
            wh, sh = max(6, min(want, h - mh)), 0
        mh = h - wh - sh
        self._draw_weather(cv, r, c, wh, w)
        self._draw_markets(cv, r + wh, c, mh, w)
        if sh:
            self._draw_side(cv, now, r + wh + mh, c, sh, w)

    def _stale(self, sec) -> str:
        return "STALE" if sec.stale and sec.data is not None else ""

    def _draw_weather(self, cv: Canvas, r0: int, c0: int, h: int,
                      w: int) -> None:
        sec = self.service.weather
        cv.box(r0, c0, h, w, "WEATHER: " + self.service.place,
               self._stale(sec), right_sgr=RED)
        x = sec.data
        c = c0 + 2
        if x is None:
            cv.put(r0 + 2, c, (("NO DATA: " + sec.error) if sec.error
                               else "LOADING...")[:w - 4],
                   RED if sec.error else YELLOW)
            return
        if x.temp is not None:
            cv.put(r0 + 1, c, "NOW", WHITE)
            cv.put(r0 + 1, c + 6, "%d°C" % round(x.temp), YELLOW)
            cv.put(r0 + 1, c + 13, x.sky[:w - 17], GREEN)
        if x.wind is not None:
            cv.put(r0 + 2, c, "WIND", WHITE)
            cv.put(r0 + 2, c + 6, "%d KM/H" % round(x.wind), GREEN)
        for i, (date, code, hi, lo) in enumerate(x.days[:max(0, h - 5)]):
            day = time.strftime("%a", time.strptime(date, "%Y-%m-%d")).upper()
            r = r0 + 4 + i
            cv.put(r, c, "TODAY" if i == 0 else day, WHITE)
            cv.put(r, c + 6, "%3d/%-3d" % (round(hi), round(lo)), YELLOW)
            cv.put(r, c + 13, WMO.get(code, "?")[:w - 17], GREEN)

    # -- the third panel, on a wide screen ----------------------------------------
    def _side(self, now: float) -> str:
        """The third panel's turn: one of the "side" list (the network
        is left out by default: not much use on a news screen)."""
        want = self.opt("side")
        if isinstance(want, str):
            want = [want]
        sides = [s for s in (want or []) if s in SIDES] or ["clocks"]
        secs = max(1.0, float(self.opt("side_secs")))
        return sides[int(now // secs) % len(sides)]

    def _draw_side(self, cv: Canvas, now: float, r0: int, c0: int, h: int,
                   w: int) -> None:
        if self._side(now) == "clocks":
            self._draw_clocks(cv, r0, c0, w, h)
        else:
            self._draw_network(cv, r0, c0, w, h)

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

    def _draw_clocks(self, cv: Canvas, r0: int, c0: int, w: int,
                     h: int) -> None:
        cv.box(r0, c0, h, w, "WORLD CLOCKS")
        inner = h - 2
        clocks = self._clock_list()
        # one column if they fit, or if two would leave no room for names
        ncol = 1 if len(clocks) <= inner - 2 or w < MARKETS_W else 2
        col_w = (w - 4) // ncol
        name_w = col_w - 11                   # "NAME  HH:MM DDD" and a gap
        slots = max(0, inner - 2) * ncol      # leave a gap and the sun line
        wall = self.wall()
        shown = 0
        for name, zone in clocks:
            if shown >= slots:
                break
            tz = self._zone(zone)
            if tz is None:
                continue
            t = datetime.fromtimestamp(wall, tz)
            if len(name) > name_w:
                cut = name.rfind(" ", 0, name_w + 1)
                name = name[:cut if cut > 0 else name_w]
            r = r0 + 1 + shown // ncol
            c = c0 + 2 + (shown % ncol) * (col_w + 1)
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
            r = r0 + inner
            cv.put(r, c0 + 2, "SUNRISE", WHITE)
            cv.put(r, c0 + 10, rise, YELLOW)
            cv.put(r, c0 + 17, "SUNSET", WHITE)
            cv.put(r, c0 + 24, sets, YELLOW)
            if mins > 0 and w >= 4 + 43:      # and the daylight, if it fits
                cv.put(r, c0 + 31, "DAYLIGHT", WHITE)
                cv.put(r, c0 + 40, "%d:%02d" % divmod(mins, 60), YELLOW)
        elif shown == 0:
            cv.put(r0 + 1, c0 + 2, "LOADING...", YELLOW)

    def _host(self):
        """The Host this terminal is on: a TN3270 connection has it, an
        SNA LU's is its PU's."""
        return (getattr(self.port, "host", None)
                or getattr(getattr(self.port, "pu", None), "host", None))

    def _network_lines(self, narrow: bool = False
                       ) -> List[List[Tuple[int, str, str]]]:
        """One list of (column, text, colour) per line: each PU and its
        LUs in session, then the TN3270 connections.  Narrow: closer
        together, for the column at the side of an 80-column screen."""
        host = self._host()
        if host is None:
            return []
        b, c = (11, 22) if narrow else (13, 24)
        lines = []
        for pu in list(host.pus.values()):
            xid = getattr(pu, "peer_xid", b"") or b""
            kind = ("T2.1" if xid and xid[0] >> 4 == 3
                    else "PU 2.0" if xid[:1] == b"\x02" else "")
            up = pu.state == "ACTIVE"
            lines.append([(0, pu.name, WHITE),
                          (b, pu.state, GREEN if up else YELLOW),
                          (c, kind, TURQ)])
            for lu in list(pu.lus.values()):
                if lu.state != "DATA":
                    continue
                lines.append([(2, lu.name, WHITE), (b, lu.applid, TURQ),
                              (c, "%dx%d" % lu.screen_size, GREEN)])
        tn = getattr(host, "tn", None)
        sessions = list(getattr(tn, "sessions", None) or [])
        if tn is not None:
            n = len(sessions)
            lines.append([(0, "TN3270", WHITE),
                          (b, "PORT %d" % tn.port, GREEN),
                          (c, ("%d SESS" % n) if narrow else
                           "%d SESSION%s" % (n, "" if n == 1 else "S"),
                           TURQ)])
            for s in sessions:
                lines.append([(2, s.name, WHITE),
                              (b, s.applid or "USS", TURQ),
                              (c, "%dx%d" % s.screen_size, GREEN)])
        return lines

    def _draw_network(self, cv: Canvas, r0: int, c0: int, w: int,
                      h: int) -> None:
        cv.box(r0, c0, h, w, "NETWORK")
        host = self._host()
        inner = h - 2
        narrow = w < MARKETS_W
        lines = self._network_lines(narrow)
        room = inner - 1                       # the last row: the counters
        if not lines:
            lines = [[(0, "NO LINKS YET", YELLOW)]]
        if len(lines) > room:
            more = len(lines) - (room - 1)
            lines = lines[:room - 1] + [[(2, "+%d MORE" % more, YELLOW)]]
        for i, line in enumerate(lines):
            for col, text, sgr in line:
                cv.put(r0 + 1 + i, c0 + 2 + col, str(text)[:w - 4 - col],
                       sgr)
        if host is not None and (host.frames_in or host.frames_out):
            n = ["{:,}".format(n) for n in (host.frames_in, host.frames_out,
                                             host.pius_in, host.pius_out)]
            text = "FRAMES IN %s OUT %s  PIUS IN %s OUT %s" % tuple(n)
            if len(text) > w - 4:              # the frames only, then
                text = "FRAMES IN %s OUT %s" % tuple(n[:2])
            cv.put(r0 + inner, c0 + 2, text[:w - 4], BLUE)

    def _draw_markets(self, cv: Canvas, r0: int, c0: int, h: int,
                      w: int) -> None:
        sec = self.service.markets
        cv.box(r0, c0, h, w, "MARKETS (DELAYED)", self._stale(sec),
               right_sgr=RED)
        quotes: List[Quote] = sec.data or []
        if not quotes:
            cv.put(r0 + 2, c0 + 2, ("NO DATA: " + sec.error)[:w - 4]
                   if sec.error else "LOADING...",
                   RED if sec.error else YELLOW)
            return
        for i, q in enumerate(quotes[:h - 2]):
            r, c = r0 + 1 + i, c0 + 2
            up = q.change >= 0
            colour = GREEN if up else RED
            cv.put(r, c, q.name[:8], WHITE)
            cv.right(r, c + 19, money(q.price), TURQ)
            if w < MARKETS_W:                  # narrow: price and per cent
                cv.right(r, c0 + w - 2, "%+.2f%%" % q.pct, colour)
                continue
            cv.right(r, c + 28, "%+.2f" % q.change, colour)
            cv.right(r, c + 36, "%+.2f%%" % q.pct, colour)
            cv.put(r, c + 38, spark(q.closes, max(0, w - 42)), colour)

    def _draw_news(self, cv: Canvas, rect, two: bool) -> None:
        """The headlines: one line each, or two beside a column of boxes."""
        pages = self._page_list()
        self.page = min(self.page, len(pages) - 1)
        first, count, kind = pages[self.page]
        if kind == "post":
            return self._draw_posts(cv, rect, first, count)
        sec = self.service.news
        top, c0, h, w = rect
        stories = self._headlines()
        sources = " ".join(dict.fromkeys(s.source for s in stories))
        right = "PAGE %d/%d" % (self.page + 1, self._pages())
        if self._stale(sec):
            right = "STALE  " + right
        cv.box(top, c0, h, w, "HEADLINES" + (": " + sources
                                              if sources else ""),
               right, right_sgr=RED if sec.stale else TURQ)
        if not stories:
            cv.put(top + 2, c0 + 2, ("NO DATA: " + sec.error)[:w - 4]
                   if sec.error else "LOADING...",
                   RED if sec.error else YELLOW)
            return
        for i, s in enumerate(stories[first:first + count]):
            r = top + 1 + i * (2 if two else 1)
            n = first + i + 1
            cv.right(r, c0 + 4, str(n), YELLOW)
            cv.put(r, c0 + 5, s.source[:6], TURQ)
            when = self._when(s.when)
            width = w - 13 - len(when) - 3
            if two:
                # the second line under the title; when narrow, from under
                # the source, for more room
                c2 = c0 + (12 if w >= 60 else 5)
                line1, line2 = two_lines(s.title, width, c0 + w - 2 - c2)
                cv.put(r, c0 + 12, line1, GREEN)
                cv.put(r + 1, c2, line2, GREEN)
            else:
                cv.put(r, c0 + 12, s.title[:width], GREEN)
            cv.right(r, c0 + w - 2, when, BLUE)

    def _draw_posts(self, cv: Canvas, rect, first: int, count: int) -> None:
        """Bluesky and Mastodon posts, two lines each: who, then what."""
        sec = self.service.social
        top, c0, h, w = rect
        posts = self._stories()[first:first + count]
        who = " ".join(dict.fromkeys(self._short(s.title)
                                     for s in self._posts()))
        right = "PAGE %d/%d" % (self.page + 1, self._pages())
        if self._stale(sec):
            right = "STALE  " + right
        cv.box(top, c0, h, w, "POSTS: " + who, right,
               right_sgr=RED if sec.stale else TURQ)
        c2 = c0 + (12 if w >= 60 else 5)
        r = top + 1
        for i, s in enumerate(posts):
            lines = self._post_lines(s, w, h - 2)
            if r + len(lines) > top + h - 1:
                break
            cv.right(r, c0 + 4, str(first + i + 1), YELLOW)
            cv.put(r, c0 + 5, s.source[:6], TURQ)
            cv.put(r, c0 + 12, lines[0], GREEN)
            cv.put(r, c0 + 12, lines[0][:len(self._short(s.title))], WHITE)
            cv.right(r, c0 + w - 2, self._when(s.when), BLUE)
            for k, line in enumerate(lines[1:], 1):
                cv.put(r + k, c2, line, GREEN)
            r += len(lines)

    def _post_lines(self, s: Story, w: int, room: int) -> List[str]:
        """A post on a pane w wide: its name and text, in as many lines as
        it needs, up to post_lines (and the room there is)."""
        when = self._when(s.when)
        n = max(1, min(int(self.opt("post_lines")), room))
        return wrap_lines(self._short(s.title) + "  "
                          + s.summary.replace("\n\n", " "),
                          w - 13 - len(when) - 3,
                          w - 2 - (12 if w >= 60 else 5), n) or [""]

    @staticmethod
    def _short(handle: str) -> str:
        """@name for @name@server (Mastodon), on the dashboard."""
        at = handle.find("@", 1)
        return handle[:at] if at > 0 else handle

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
            _, _, news, two = self._dash_layout()
            return self._draw_news(cv, news, two)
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
        cv.box(2, 0, h, w, "%s %d OF %d: %s" % (
            "POST" if s.kind == "post" else "STORY", self.view + 1,
            len(stories), s.source), right)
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
        # the status line goes to the right with the title bar at the
        # bottom, so it doesn't stay in one place either
        status = (self._status_text(), self.live, self._title_bottom())
        if full or final or status != self.sent_status:
            text = status[0][:self.cols - 1]
            text = (text.rjust if status[2] else text.ljust)(self.cols - 1)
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
