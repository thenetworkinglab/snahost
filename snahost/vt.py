# SPDX-License-Identifier: GPL-3.0-or-later
"""A small VT100/xterm screen emulator: enough of ECMA-48 and the xterm
extensions for shells and full-screen programs (including Claude Code) to
draw on it.  Output from the program is fed in with feed(); the screen is
a grid of (character, Attr) cells; rows that changed are recorded in
`dirty`.  Answers to queries the program makes (cursor position, device
attributes) collect in `replies` and must be written back to the program.

Colours are kept as the program sent them: None (default), an index
0-255, or an (r, g, b) tuple.  Mapping them onto a 3270 is the
converter's job."""
from __future__ import annotations

import codecs
import unicodedata
from collections import deque
from typing import Deque, List, NamedTuple, Optional, Set, Tuple, Union

Color = Union[None, int, Tuple[int, int, int]]


class Attr(NamedTuple):
    fg: Color = None
    bg: Color = None
    bold: bool = False
    dim: bool = False
    underline: bool = False
    reverse: bool = False
    blink: bool = False
    hidden: bool = False


DEFAULT = Attr()
BLANK = (" ", DEFAULT)

# DEC special graphics (ESC ( 0), as used for line drawing
DEC_GRAPHICS = {
    "`": "◆", "a": "▒", "f": "°", "g": "±", "j": "┘", "k": "┐", "l": "┌",
    "m": "└", "n": "┼", "o": "⎺", "p": "⎻", "q": "─", "r": "⎼", "s": "⎽",
    "t": "├", "u": "┤", "v": "┴", "w": "┬", "x": "│", "y": "≤", "z": "≥",
    "{": "π", "|": "≠", "}": "£", "~": "·",
}

GROUND, ESC, CSI, STRING, ESC_CHARSET, ESC_SKIP = range(6)


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


class Terminal:
    HISTORY = 2000                       # scrollback lines kept

    def __init__(self, rows: int = 24, cols: int = 80):
        self.rows, self.cols = rows, cols
        # lines that scrolled off the top of the main screen, oldest first
        self.history: Deque[list] = deque(maxlen=self.HISTORY)
        self.history_total = 0               # lines ever added to history
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.replies = bytearray()
        self.bell = False
        self.title = ""
        self.reset()

    # -- state --------------------------------------------------------------
    def reset(self) -> None:
        self.main = self._blank_screen()
        self.alt = None                  # the other buffer while on alt screen
        self.buf = self.main
        self.y = self.x = 0
        self.attr = DEFAULT
        self.wrap_pending = False
        self.top, self.bottom = 0, self.rows - 1
        self.saved = (0, 0, DEFAULT)
        self.autowrap = True
        self.origin = False
        self.insert = False
        self.app_cursor = False          # DECCKM: arrows send ESC O x
        self.cursor_visible = True
        self.bracketed_paste = False
        self.g = ["B", "B"]              # G0, G1 designations
        self.gl = 0                      # which of G0/G1 is in use
        self.state = GROUND
        self.params = ""
        self.string_esc = False
        self.dirty: Set[int] = set(range(self.rows))

    def _blank_screen(self) -> List[list]:
        return [[BLANK] * self.cols for _ in range(self.rows)]

    def _blank(self) -> tuple:
        """Erased cells take the current background colour (xterm bce)."""
        a = self.attr
        return (" ", Attr(bg=a.bg)) if a.bg is not None else BLANK

    def resize(self, rows: int, cols: int) -> None:
        self.rows, self.cols = rows, cols
        self.reset()

    def text(self) -> str:
        """The screen as plain text, trailing blanks removed (for tests)."""
        lines = ["".join(c for c, _ in row).rstrip() for row in self.buf]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines)

    def take_dirty(self) -> Set[int]:
        d, self.dirty = self.dirty, set()
        return d

    # -- input ----------------------------------------------------------------
    def feed(self, data: bytes) -> None:
        for ch in self._decoder.decode(data):
            self._char(ch)

    def _char(self, ch: str) -> None:
        o = ord(ch)
        st = self.state
        if st == STRING:                 # OSC/DCS/APC/PM: ends at BEL or ST
            if o == 0x07 or (self.string_esc and ch == "\\"):
                self._string_done()
                self.state = GROUND
            elif o == 0x1B:
                self.string_esc = True
            else:
                self.string_esc = False
                if len(self.params) < 512:
                    self.params += ch
            return
        if o == 0x1B:
            self.state, self.params = ESC, ""
            return
        if o in (0x18, 0x1A):            # CAN, SUB: abort a sequence
            self.state = GROUND
            return
        if o < 0x20 or o == 0x7F:
            self._control(o)
            return
        if st == GROUND:
            self._print(ch)
        elif st == ESC:
            self._esc(ch)
        elif st == CSI:
            if "\x30" <= ch <= "\x3f" or "\x20" <= ch <= "\x2f":
                self.params += ch
            else:
                self.state = GROUND
                self._csi(ch)
        elif st == ESC_CHARSET:
            self.g[self._charset_slot] = ch
            self.state = GROUND
        elif st == ESC_SKIP:
            self.state = GROUND

    def _control(self, o: int) -> None:
        if o == 0x07:
            self.bell = True
        elif o == 0x08:
            self.wrap_pending = False
            self.x = max(0, self.x - 1)
        elif o == 0x09:
            self._tab(1)
        elif o in (0x0A, 0x0B, 0x0C):
            self._linefeed()
        elif o == 0x0D:
            self.wrap_pending = False
            self.x = 0
        elif o == 0x0E:
            self.gl = 1
        elif o == 0x0F:
            self.gl = 0

    # -- printing -----------------------------------------------------------
    def _print(self, ch: str) -> None:
        if self.g[self.gl] == "0":
            ch = DEC_GRAPHICS.get(ch, ch)
        w = char_width(ch)
        if w == 0:
            return
        if self.wrap_pending:
            if self.autowrap:
                self.x = 0
                self._linefeed()
            self.wrap_pending = False
        if w == 2 and self.x == self.cols - 1:
            if self.autowrap:
                self.x = 0
                self._linefeed()
            else:
                ch, w = "?", 1
        row = self.buf[self.y]
        if self.insert:
            for _ in range(w):
                row.insert(self.x, BLANK)
                row.pop()
        cell = (ch, self.attr)
        row[self.x] = cell
        if w == 2:
            row[self.x + 1] = ("", self.attr)      # right half of a wide char
        self.dirty.add(self.y)
        if self.x + w >= self.cols:
            self.x = self.cols - 1
            self.wrap_pending = True
        else:
            self.x += w

    def _linefeed(self) -> None:
        self.wrap_pending = False
        if self.y == self.bottom:
            self._scroll_up(1)
        elif self.y < self.rows - 1:
            self.y += 1

    def _reverse_index(self) -> None:
        self.wrap_pending = False
        if self.y == self.top:
            self._scroll_down(1)
        elif self.y > 0:
            self.y -= 1

    def _tab(self, n: int) -> None:
        self.wrap_pending = False
        for _ in range(n):
            self.x = min(self.cols - 1, (self.x // 8 + 1) * 8)

    def _back_tab(self, n: int) -> None:
        for _ in range(n):
            self.x = max(0, ((self.x - 1) // 8) * 8)

    # -- scrolling ----------------------------------------------------------
    def _scroll_up(self, n: int, top: Optional[int] = None) -> None:
        top = self.top if top is None else top
        n = min(n, self.bottom - top + 1)
        for _ in range(n):
            gone = self.buf.pop(top)
            if top == 0 and self.alt is None:       # off the main screen
                self.history.append(gone)
                self.history_total += 1
            self.buf.insert(self.bottom, [self._blank()] * self.cols)
        self.dirty.update(range(top, self.bottom + 1))

    def _scroll_down(self, n: int, top: Optional[int] = None) -> None:
        top = self.top if top is None else top
        n = min(n, self.bottom - top + 1)
        for _ in range(n):
            del self.buf[self.bottom]
            self.buf.insert(top, [self._blank()] * self.cols)
        self.dirty.update(range(top, self.bottom + 1))

    # -- erasing ------------------------------------------------------------
    def _erase(self, y: int, x0: int, x1: int) -> None:
        """Erase columns x0..x1-1 of row y."""
        row = self.buf[y]
        b = self._blank()
        for x in range(max(0, x0), min(self.cols, x1)):
            row[x] = b
        self.dirty.add(y)

    def _erase_display(self, mode: int) -> None:
        if mode == 0:
            self._erase(self.y, self.x, self.cols)
            for y in range(self.y + 1, self.rows):
                self._erase(y, 0, self.cols)
        elif mode == 1:
            for y in range(0, self.y):
                self._erase(y, 0, self.cols)
            self._erase(self.y, 0, self.x + 1)
        elif mode in (2, 3):
            for y in range(self.rows):
                self._erase(y, 0, self.cols)

    def _erase_line(self, mode: int) -> None:
        if mode == 0:
            self._erase(self.y, self.x, self.cols)
        elif mode == 1:
            self._erase(self.y, 0, self.x + 1)
        elif mode == 2:
            self._erase(self.y, 0, self.cols)

    # -- cursor ---------------------------------------------------------------
    def _goto(self, y: int, x: int) -> None:
        self.wrap_pending = False
        if self.origin:
            y = min(max(y + self.top, self.top), self.bottom)
        self.y = min(max(y, 0), self.rows - 1)
        self.x = min(max(x, 0), self.cols - 1)

    def _save_cursor(self) -> None:
        self.saved = (self.y, self.x, self.attr)

    def _restore_cursor(self) -> None:
        self.y, self.x, self.attr = self.saved
        self.wrap_pending = False

    # -- escape sequences ---------------------------------------------------
    def _esc(self, ch: str) -> None:
        self.state = GROUND
        if ch == "[":
            self.state, self.params = CSI, ""
        elif ch in "]P_^X":
            self.state, self.params, self.string_esc = STRING, ch, False
        elif ch in "()":
            self._charset_slot = 0 if ch == "(" else 1
            self.state = ESC_CHARSET
        elif ch in "*+-./#%":
            self.state = ESC_SKIP
        elif ch == "7":
            self._save_cursor()
        elif ch == "8":
            self._restore_cursor()
        elif ch == "D":
            self._linefeed()
        elif ch == "E":
            self.x = 0
            self._linefeed()
        elif ch == "M":
            self._reverse_index()
        elif ch == "c":
            self.reset()
        # ESC = / ESC > (keypad modes), ESC \ (stray ST) and others: ignored

    def _string_done(self) -> None:
        s = self.params
        if s.startswith("]"):
            num, _, text = s[1:].partition(";")
            if num in ("0", "2"):
                self.title = text

    def _csi(self, final: str) -> None:
        raw = self.params
        private = raw[:1] if raw[:1] in "?<=>" else ""
        inter = "".join(c for c in raw if "\x20" <= c <= "\x2f")
        body = raw[len(private):].rstrip(" !\"#$%&'()*+,-./")
        args: List[int] = []
        subs: List[List[int]] = []
        for part in body.split(";") if body else []:
            pieces = [int(p) if p.isdigit() else 0 for p in part.split(":")]
            args.append(pieces[0] if part else 0)
            subs.append(pieces)

        def a(i: int, default: int = 1) -> int:
            v = args[i] if i < len(args) else 0
            return v if v else default

        if inter:
            self._csi_inter(private, inter, final, args)
            return
        if final == "m" and not private:
            self._sgr(args, subs)
        elif final in "hl":
            self._modes(private, args, final == "h")
        elif private == "?" and final == "n":
            if a(0, 0) == 6:
                self._reply("\x1b[?%d;%dR" % (self.y + 1, self.x + 1))
        elif private == ">" and final == "c":
            self._reply("\x1b[>0;95;0c")
        elif private:
            return                       # kitty keyboard, XTVERSION, etc.
        elif final == "A":
            self._move_rel(-a(0), 0)
        elif final in "Be":
            self._move_rel(a(0), 0)
        elif final in "Ca":
            self._move_rel(0, a(0))
        elif final == "D":
            self._move_rel(0, -a(0))
        elif final == "E":
            self._move_rel(a(0), 0)
            self.x = 0
        elif final == "F":
            self._move_rel(-a(0), 0)
            self.x = 0
        elif final in "G`":
            self.wrap_pending = False
            self.x = min(max(a(0) - 1, 0), self.cols - 1)
        elif final in "Hf":
            self._goto(a(0) - 1, a(1) - 1)
        elif final == "d":
            self.wrap_pending = False
            y = a(0) - 1 + (self.top if self.origin else 0)
            self.y = min(max(y, 0), self.rows - 1)
        elif final == "I":
            self._tab(a(0))
        elif final == "Z":
            self._back_tab(a(0))
        elif final == "J":
            self._erase_display(a(0, 0))
        elif final == "K":
            self._erase_line(a(0, 0))
        elif final == "X":
            self._erase(self.y, self.x, self.x + a(0))
        elif final == "@":
            row = self.buf[self.y]
            for _ in range(min(a(0), self.cols - self.x)):
                row.insert(self.x, self._blank())
                row.pop()
            self.dirty.add(self.y)
        elif final == "P":
            row = self.buf[self.y]
            for _ in range(min(a(0), self.cols - self.x)):
                del row[self.x]
                row.append(self._blank())
            self.dirty.add(self.y)
        elif final == "L":
            if self.top <= self.y <= self.bottom:
                self._scroll_down(a(0), top=self.y)
                self.x = 0
        elif final == "M":
            if self.top <= self.y <= self.bottom:
                self._scroll_up(a(0), top=self.y)
                self.x = 0
        elif final == "S":
            self._scroll_up(a(0))
        elif final == "T":
            self._scroll_down(a(0))
        elif final == "b":
            if self.x > 0:
                prev = self.buf[self.y][self.x - 1][0] or " "
                for _ in range(min(a(0), 1000)):
                    self._print(prev)
        elif final == "r":
            top, bottom = a(0) - 1, a(1, self.rows) - 1
            if 0 <= top < bottom < self.rows:
                self.top, self.bottom = top, bottom
                self._goto(0, 0)
        elif final == "s":
            self._save_cursor()
        elif final == "u":
            self._restore_cursor()
        elif final == "n":
            if a(0, 0) == 5:
                self._reply("\x1b[0n")
            elif a(0, 0) == 6:
                y = self.y - (self.top if self.origin else 0)
                self._reply("\x1b[%d;%dR" % (y + 1, self.x + 1))
        elif final == "c":
            if a(0, 0) == 0:
                self._reply("\x1b[?1;2c")             # VT100 with AVO
        elif final == "t":
            if a(0, 0) == 18:
                self._reply("\x1b[8;%d;%dt" % (self.rows, self.cols))
        # g (tab clear), i (media copy) and others: ignored

    def _csi_inter(self, private: str, inter: str, final: str,
                   args: List[int]) -> None:
        if inter == "!" and final == "p":                # DECSTR soft reset
            self.attr, self.insert, self.origin = DEFAULT, False, False
            self.top, self.bottom = 0, self.rows - 1
            self.app_cursor, self.cursor_visible = False, True
        elif inter == "$" and final == "p":              # DECRQM
            mode = args[0] if args else 0
            known = {1: self.app_cursor, 7: self.autowrap,
                     25: self.cursor_visible, 1049: self.alt is not None,
                     2004: self.bracketed_paste}
            if private == "?":
                v = (1 if known[mode] else 2) if mode in known else 0
                self._reply("\x1b[?%d;%d$y" % (mode, v))
            else:
                self._reply("\x1b[%d;0$y" % mode)
        # CSI Ps SP q (cursor style) and others: ignored

    def _move_rel(self, dy: int, dx: int) -> None:
        self.wrap_pending = False
        lo, hi = 0, self.rows - 1
        if self.top <= self.y <= self.bottom:
            lo, hi = self.top, self.bottom
        self.y = min(max(self.y + dy, lo), hi)
        self.x = min(max(self.x + dx, 0), self.cols - 1)

    def _modes(self, private: str, args: List[int], on: bool) -> None:
        for m in args:
            if private == "?":
                if m == 1:
                    self.app_cursor = on
                elif m == 6:
                    self.origin = on
                    self._goto(0, 0)
                elif m == 7:
                    self.autowrap = on
                elif m == 25:
                    self.cursor_visible = on
                elif m in (47, 1047, 1049):
                    self._alt_screen(on, save=(m == 1049))
                elif m == 2004:
                    self.bracketed_paste = on
            elif m == 4:
                self.insert = on

    def _alt_screen(self, on: bool, save: bool) -> None:
        if on and self.alt is None:
            if save:
                self._save_cursor()
            self.alt = self.main
            self.buf = self._blank_screen()
        elif not on and self.alt is not None:
            self.buf, self.alt = self.alt, None
            self.main = self.buf
            if save:
                self._restore_cursor()
        self.dirty.update(range(self.rows))

    def _sgr(self, args: List[int], subs: List[List[int]]) -> None:
        if not args:
            args, subs = [0], [[0]]
        a = self.attr._asdict()
        i = 0
        while i < len(args):
            p, sub = args[i], subs[i]
            if p == 0:
                a = DEFAULT._asdict()
            elif p == 1:
                a["bold"] = True
            elif p == 2:
                a["dim"] = True
            elif p == 4:
                a["underline"] = not (len(sub) > 1 and sub[1] == 0)
            elif p in (5, 6):
                a["blink"] = True
            elif p == 7:
                a["reverse"] = True
            elif p == 8:
                a["hidden"] = True
            elif p == 21:
                a["underline"] = True
            elif p == 22:
                a["bold"] = a["dim"] = False
            elif p == 24:
                a["underline"] = False
            elif p == 25:
                a["blink"] = False
            elif p == 27:
                a["reverse"] = False
            elif p == 28:
                a["hidden"] = False
            elif 30 <= p <= 37:
                a["fg"] = p - 30
            elif 40 <= p <= 47:
                a["bg"] = p - 40
            elif 90 <= p <= 97:
                a["fg"] = p - 90 + 8
            elif 100 <= p <= 107:
                a["bg"] = p - 100 + 8
            elif p == 39:
                a["fg"] = None
            elif p == 49:
                a["bg"] = None
            elif p in (38, 48, 58):
                color, used = self._ext_color(args, subs, i)
                if p != 58:
                    a["fg" if p == 38 else "bg"] = color
                i += used
            i += 1
        self.attr = Attr(**a)

    @staticmethod
    def _ext_color(args, subs, i) -> Tuple[Color, int]:
        """38;5;n / 38;2;r;g;b, or the colon forms 38:5:n / 38:2::r:g:b.
        Returns (colour, number of extra ';' parameters consumed)."""
        sub = subs[i]
        if len(sub) > 1:                                  # colon form
            if sub[1] == 5 and len(sub) > 2:
                return sub[2] & 0xFF, 0
            if sub[1] == 2 and len(sub) >= 5:
                rgb = sub[-3:]
                return (rgb[0] & 0xFF, rgb[1] & 0xFF, rgb[2] & 0xFF), 0
            return None, 0
        if i + 1 < len(args) and args[i + 1] == 5 and i + 2 < len(args):
            return args[i + 2] & 0xFF, 2
        if i + 1 < len(args) and args[i + 1] == 2 and i + 4 < len(args):
            return (args[i + 2] & 0xFF, args[i + 3] & 0xFF,
                    args[i + 4] & 0xFF), 4
        return None, len(args) - i - 1

    def _reply(self, s: str) -> None:
        self.replies += s.encode("ascii")
