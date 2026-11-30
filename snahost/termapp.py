# SPDX-License-Identifier: GPL-3.0-or-later
"""A 3270-to-VT100 protocol converter: runs a terminal program (normally
ssh) on a pseudo-terminal and shows it on the 3270 session.

Screen layout (24x80; a bigger screen from --screen grows the same way):
    rows 0-21   the program's 22x80 terminal, one protected field
    row 22      status line (key help, or session details with PF1)
    row 23      ===> input field, 73 characters

The 3270 is block mode: nothing arrives until the user presses ENTER, a
PF or a PA key.  ENTER sends the typed text and then Return; the PF/PA
keys stand in for the keys a 3270 doesn't have (Esc, Tab, arrows, Ctrl-C).

The session is half-duplex flip-flop, so the host may only write while it
holds the direction.  After each key the host has it: program output is
sent as it arrives (keyboard locked: X SYSTEM on CM), and the
direction goes back with the keyboard unlocked once the program has been
quiet for a moment.  Output that arrives while the user holds the
direction is drawn at the next key press (PA2 just redraws).  With
flow="free" updates are sent regardless, to test whether CM accepts that.
"""
from __future__ import annotations

import colorsys
import logging
import re
import shlex
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from . import ds3270, indfile, vt
from .ds3270 import A_HIGH, A_NODISP, A_PROT, IC, RA, SBA, SF, enc_addr, enc_attr

log = logging.getLogger("snahost")

ROWS, COLS = 24, 80                        # the default layout (Model 2)
TROWS = 22                                 # terminal rows shown
STATUS = TROWS * COLS                      # 1760: status line attribute
PROMPT = 23 * COLS                         # 1840: "===>" attribute
INPUT_SF = PROMPT + 5                      # 1845: input field attribute
INPUT = INPUT_SF + 1                       # 1846: first input position
END_SF = ROWS * COLS - 1                   # 1919: attribute of rows 0-21
INPUT_LEN = END_SF - INPUT                 # 73

SA = 0x28                                  # Set Attribute order
XA_ALL, XA_HIGHLIGHT, XA_COLOR = 0x00, 0x41, 0x42

# 3270 extended colours and the RGB used to match terminal colours to them
BLUE, RED, PINK, GREEN, TURQUOISE, YELLOW, WHITE = (
    0xF1, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7)
HL_DEFAULT, HL_BLINK, HL_REVERSE, HL_UNDERSCORE = 0x00, 0xF1, 0xF2, 0xF4

ANSI16 = {0: None, 1: RED, 2: GREEN, 3: YELLOW, 4: BLUE, 5: PINK,
          6: TURQUOISE, 7: WHITE, 8: BLUE, 9: RED, 10: GREEN, 11: YELLOW,
          12: BLUE, 13: PINK, 14: TURQUOISE, 15: WHITE}

WATCH_MSG = "Watching: the keyboard stays locked until you press Attn (Esc)."
KEY_HELP = ("PF1=More 3=Esc 4=Tab 5=BkTab 7/8=Up/Dn 10/11=Lt/Rt 12=Ctrl "
            "13=Watch PA1=^C")
KEY_HELP2 = ("PF19/20=Scroll back/fwd  PF2=No Return  PF6=Ctrl-D  PF9=BkSp  "
             "PA2=Redraw")
SCROLL_PAGE = 20                      # lines per PF19/PF20


def ctrl_keys(text: str) -> bytes:
    """PF12: each typed character as its Control key, so x gives Ctrl-X
    and xc gives Ctrl-X Ctrl-C.  Space and @ give NUL, ? gives DEL, and
    anything without a Control form is sent as typed."""
    out = bytearray()
    for ch in text:
        c = ord(ch.upper()) if ch.isascii() else 0x100
        if c == 0x20:
            out.append(0)
        elif c == 0x3F:
            out.append(0x7F)
        elif 0x40 <= c <= 0x5F:
            out.append(c - 0x40)
        else:
            out += ch.encode("utf-8")
    return bytes(out)

# Characters EBCDIC 037 lacks, drawn with what it has
FALLBACK = {
    "─": "-", "━": "-", "═": "=", "│": "|", "┃": "|", "║": "|",
    "╌": "-", "┄": "-", "┈": "-", "╎": "|", "┆": "|", "┊": "|",
    "⎺": "-", "⎻": "-", "⎼": "-", "⎽": "_", "▔": "-", "▁": "_",
    "◆": "*", "▒": "#", "░": "#", "▓": "#", "█": "#", "▌": "|", "▐": "|",
    "●": "*", "⏺": "*", "•": "*", "◉": "*", "○": "o", "◯": "o", "◦": "o",
    "✻": "*", "✶": "*", "✳": "*", "✢": "*", "✽": "*", "✱": "*", "∗": "*",
    "⎿": "L", "↳": "L", "…": ".", "‥": ".", "⋯": ".",
    "→": ">", "←": "<", "↑": "^", "↓": "v", "⇒": ">", "⇐": "<",
    "▶": ">", "▸": ">", "►": ">", "❯": ">", "›": ">", "‹": "<", "◀": "<",
    "▲": "^", "▼": "v", "△": "^", "▽": "v",
    "✓": "v", "✔": "v", "✗": "x", "✘": "x", "×": "x",
    "‘": "'", "’": "'", "‚": ",", "“": '"', "”": '"', "„": '"',
    "–": "-", "—": "-", "−": "-", "‐": "-", "‑": "-",
    "≤": "<", "≥": ">", "≠": "#", "π": "p", "·": ".", "⋅": ".",
    " ": " ", " ": " ", "​": "",
}
for _c in "┌┐└┘├┤┬┴┼╭╮╰╯╔╗╚╝╠╣╦╩╬┏┓┗┛┣┫┳┻╋":
    FALLBACK[_c] = "+"

# Other characters drawn with the nearest one in the CP310 set (GE)
GE_ALIAS = {
    "╭": "┌", "╮": "┐", "╰": "└", "╯": "┘", "⎿": "└",
    "━": "─", "┃": "│", "═": "─", "║": "│",
    "╌": "─", "┄": "─", "┈": "─", "╎": "│", "┆": "│", "┊": "│",
    "▘": "▀", "▝": "▀", "▖": "▄", "▗": "▄", "▂": "▄", "▃": "▄",
    "▍": "▌", "▎": "▌", "▏": "▌", "▕": "▐", "■": "█", "▓": "█",
    "◯": "○", "◦": "○", "◆": "⋄", "◇": "⋄", "◊": "⋄",
    "⇒": "→", "⇐": "←", "▶": "→", "◀": "←", "▲": "↑", "▼": "↓",
}
for _c in "┏┓┗┛┣┫┳┻╋╔╗╚╝╠╣╦╩╬":
    GE_ALIAS[_c] = "┌┐└┘├┤┬┴┼┌┐└┘├┤┬┴┼"["┏┓┗┛┣┫┳┻╋╔╗╚╝╠╣╦╩╬".index(_c)]
for _c in "▙▛▜▟▚▞▉▊▋▅▆▇":
    GE_ALIAS[_c] = "█"

# Without GE, block characters that cover most of the cell are drawn as
# a reverse-video space (a solid cell in the text colour)
SOLID = set("█▉▊▋▌▐▀▄▅▆▇▙▛▜▟▚▞■▓")
FALLBACK.update({"▘": "'", "▝": "'", "▖": ".", "▗": ".", "▂": "_",
                 "▃": "_", "▍": "|", "▎": "|", "▏": "|", "▕": "|"})

_ebcdic_cache: Dict[str, int] = {}
_cell_cache: Dict[Tuple[str, bool], Tuple[int, bool, bool]] = {}


def cell_code(ch: str, ge: bool) -> Tuple[int, bool, bool]:
    """(byte, via GE, solid) for one screen cell.  With ge, box drawing,
    half blocks and arrows come from the CP310 set after a GE order;
    without it, big blocks become solid cells and the rest falls back to
    to_ebcdic()."""
    key = (ch, ge)
    got = _cell_cache.get(key)
    if got is None:
        if ge and GE_ALIAS.get(ch, ch) in ds3270.GE_CP310:
            got = (ds3270.GE_CP310[GE_ALIAS.get(ch, ch)], True, False)
        elif not ge and ch in SOLID:
            got = (0x40, False, True)
        else:
            got = (to_ebcdic(ch), False, False)
        _cell_cache[key] = got
    return got


def to_ebcdic(ch: str) -> int:
    """One screen cell's character as an EBCDIC 037 graphic (never an
    order or control code)."""
    b = _ebcdic_cache.get(ch)
    if b is not None:
        return b
    s = FALLBACK.get(ch, ch)
    if len(s) != 1:
        s = s[:1] or " "
    try:
        b = s.encode(ds3270.EBCDIC)[0]
    except UnicodeEncodeError:
        base = unicodedata.normalize("NFKD", s).encode("ascii", "ignore")
        b = (base[:1].decode().encode(ds3270.EBCDIC)[0] if base else 0x6F)
    if b < 0x40 or b == 0xFF:
        b = 0x40
    _ebcdic_cache[ch] = b
    return b


def _rgb_to_3270(r: int, g: int, b: int) -> Optional[int]:
    h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    if s < 0.25 or l < 0.12 or l > 0.92:          # greys
        if l > 0.75:
            return WHITE
        return BLUE if l > 0.12 else None          # dim grey; black
    deg = h * 360
    if deg < 10 or deg >= 330:
        return RED
    if deg < 75:
        return YELLOW
    if deg < 165:
        return GREEN
    if deg < 200:
        return TURQUOISE
    if deg < 260:
        return BLUE
    return PINK


def _index_rgb(n: int) -> Tuple[int, int, int]:
    if n < 232:
        n -= 16
        steps = (0, 95, 135, 175, 215, 255)
        return steps[n // 36], steps[(n // 6) % 6], steps[n % 6]
    v = 8 + (n - 232) * 10
    return v, v, v


def color_3270(c: vt.Color) -> Optional[int]:
    """A terminal colour as a 3270 colour; None for default or black."""
    if c is None:
        return None
    if isinstance(c, tuple):
        return _rgb_to_3270(*c)
    if c < 16:
        return ANSI16[c]
    return _rgb_to_3270(*_index_rgb(c))


def map_attr(a: vt.Attr) -> Tuple[int, int]:
    """(3270 colour, 3270 highlight) for a cell.  Default text is green,
    bold default text white, dim text blue; a coloured background
    becomes reverse video in that colour."""
    fg = color_3270(a.fg)
    bg = color_3270(a.bg)
    if a.dim:
        fg = BLUE
    if fg is None:
        fg = WHITE if a.bold else GREEN
    if a.reverse:
        return (bg or fg), HL_REVERSE
    if bg is not None:
        return bg, HL_REVERSE
    if a.underline:
        return fg, HL_UNDERSCORE
    if a.blink:
        return fg, HL_BLINK
    return fg, HL_DEFAULT


def row_stream(t: vt.Terminal, r: int, ge: bool = False,
               row: Optional[list] = None) -> bytes:
    """Write orders for one terminal row (t.buf[r], or `row` drawn at row
    r): SBA, then runs of characters with Set Attribute orders where
    colour or highlight change; trailing blanks become one Repeat to
    Address."""
    row = t.buf[r] if row is None else row
    cells = []
    for ch, a in row:
        if ch == "" or a.hidden:
            ch = " "
        b, via_ge, solid = cell_code(ch, ge)
        if solid:              # the block's own colour, as reverse video
            color, hl = map_attr(a._replace(bg=None, reverse=False,
                                            underline=False, blink=False))
            if a.reverse:
                hl = HL_DEFAULT
            else:
                hl = HL_REVERSE
        else:
            color, hl = map_attr(a)
        cells.append((b, color, hl, via_ge))
    last = len(cells)
    while last > 0 and cells[last - 1][0] == 0x40 and cells[last - 1][2] == 0:
        last -= 1
    cols = t.cols
    out = bytearray([SBA]) + enc_addr(r * cols)
    out += bytes([SA, XA_ALL, 0x00])
    cur = (None, 0)
    for b, color, hl, via_ge in cells[:last]:
        if b == 0x40 and hl == 0 and not via_ge:
            color = cur[0] if cur[0] is not None else color
        if (color, hl) != cur:
            if color != cur[0]:
                out += bytes([SA, XA_COLOR, color])
            if hl != cur[1]:
                out += bytes([SA, XA_HIGHLIGHT, hl])
            cur = (color, hl)
        if via_ge:
            out.append(ds3270.GE)
        out.append(b)
    if cur != (None, 0):       # even for a full row (a tmux status bar):
        out += bytes([SA, XA_ALL, 0x00])   # what follows starts plain
    if last < cols:
        if cols - last > 4:
            out += bytes([RA]) + enc_addr((r + 1) * cols) + b"\x40"
        else:
            out += b"\x40" * (cols - last)
    return bytes(out)


DEST_RE = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.@:%+-]*$")


@dataclass
class TermConfig:
    command: List[str] = field(default_factory=lambda: ["ssh", "{dest}"])
    dest: Optional[str] = None            # fixed destination (skip the prompt)
    term: str = "xterm-256color"
    flow: str = "lock"                    # lock | free
    quiet: float = 0.5                    # give the keyboard back after this
    interval: float = 0.2                 # at most one update per interval
    max_hold: float = 0.0                 # 0 = hold the direction while busy
    cr_delay: float = 0.05                # gap between text and its Return
    spawn: Optional[Callable] = None      # (argv, rows, cols, term) -> process
    ge: str = "auto"                      # box drawing via GE: auto|on|off
    fetch: Optional[Callable] = None      # IND$FILE file reader (tests)
    xfer_delay: Optional[float] = None    # wait before the first frame
    xfer_erase: bool = True               # frames as Erase/Write, or Write
    xfer_pad: int = 0                     # null-pad frames to this length
    xfer_eb: bool = False                 # end the bracket after each frame
    xfer_query: bool = True               # Read Partition Query first
    xfer_mode: str = "dft"                # dft (OS/2 1.3 CM) | cut
    xfer_msg_close: str = "auto"          # auto | nocd | cd | skip (indfile)

    @staticmethod
    def parse_command(s: str) -> List[str]:
        return shlex.split(s)

    def needs_dest(self) -> bool:
        return any("{dest}" in a for a in self.command) and not self.dest

    def argv(self, dest: Optional[str]) -> List[str]:
        """The command line.  An ssh command also opens a shared
        connection socket, which file transfer (IND$FILE) reuses so the
        user doesn't log in a second time."""
        argv = [a.replace("{dest}", dest or "") for a in self.command]
        if argv and argv[0] == "ssh":
            argv[1:1] = ["-o", "ControlMaster=auto",
                         "-o", "ControlPath=" + indfile.CONTROL_PATH,
                         "-o", "ControlPersist=no"]
        return argv


class TermApp:
    """One 3270 session's converter.  `port` is the LU session: it
    provides send_3270(stream, cd), has_direction, clock(), watch(fd, cb),
    unwatch(fd) and name."""
    manages_direction = True

    def __init__(self, applid: str, port, cfg: TermConfig,
                 dest: Optional[str] = None):
        self.applid = applid.upper()
        self.port, self.cfg = port, cfg
        self.flow = cfg.flow
        self.dest = dest or cfg.dest
        self._layout(ROWS, COLS, False)
        self.proc = None
        self.state = "ASK" if (cfg.needs_dest() and not self.dest) else "RUN"
        self.status_mode = "keys"
        self.status_msg = ""
        self.pending_keys: List[Tuple[float, bytes]] = []
        self.last_output = 0.0
        self.last_send = -1e9
        self.hold_since: Optional[float] = None
        self.need_full = True
        self.status_dirty = False
        self.clear_input = False
        self.input_hidden = False
        self.watching = False        # PF13: keep the direction until Attn
        self.scroll = 0              # PF19/PF20: lines back from live
        self.seen_total = 0          # vt.history_total the view was set at
        self.xfer: Optional[indfile.Transfer] = None   # IND$FILE running
        self.closed = False
        self.ended_shown = False

    @property
    def secret_input(self) -> bool:
        """What the terminal sends now may be a password: the field is
        non-display, or the program has echo off.  Never logged."""
        return self.input_hidden or bool(
            self.proc is not None and self.state == "RUN"
            and self.proc.echo_off())

    def _layout(self, rows: int, cols: int, alt: bool) -> None:
        """Positions for a rows x cols screen: the terminal above, then
        the status line, then ===> and the input field."""
        self.rows, self.cols, self.alt = rows, cols, alt
        self.trows = rows - 2
        self.status_at = self.trows * cols
        self.prompt_at = (rows - 1) * cols
        self.input_sf = self.prompt_at + 5
        self.input_at = self.input_sf + 1
        self.end_sf = rows * cols - 1
        self.erase_cmd = (ds3270.CMD_ERASE_WRITE_ALT if alt
                          else ds3270.CMD_ERASE_WRITE)
        self.vt = vt.Terminal(self.trows, cols)

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        rows, cols = getattr(self.port, "screen_size", (ROWS, COLS))
        if (rows, cols) != (self.rows, self.cols):
            self._layout(rows, cols, bool(getattr(self.port, "alt_screen",
                                                  False)))
        now = self.port.clock()
        if self.state == "ASK":
            self._say("%s: snahost 3270-to-terminal gateway\r\n\r\n"
                      "Type the host to connect to (user@host) below and "
                      "press ENTER.\r\nPF3 logs off.\r\n" % self.applid)
        else:
            self._spawn()
        self.hold_since = now
        self.last_output = now
        self._send(final=self.state == "ASK")

    def _say(self, text: str) -> None:
        self.vt.feed(text.encode())

    def _spawn(self) -> None:
        argv = self.cfg.argv(self.dest)
        log.info("%s: starting %s", self.port.name, " ".join(argv))
        spawn = self.cfg.spawn or _default_spawn
        try:
            self.proc = spawn(argv, self.trows, self.cols, self.cfg.term)
        except Exception as e:                       # noqa: BLE001
            log.warning("%s: cannot start %s: %s", self.port.name, argv[0], e)
            self._say("\r\nsnahost: cannot start %s: %s\r\n" % (argv[0], e))
            self._ended("cannot start")
            return
        self.state = "RUN"
        fd = getattr(self.proc, "fileno", lambda: None)()
        if fd is not None:
            self.port.watch(fd, self.on_readable)

    def _ended(self, why: str) -> None:
        self.state = "ENDED"
        self.watching = False
        self.status_msg = "Session ended (%s). Press ENTER to log off." % why
        self.status_dirty = True
        log.info("%s: terminal program ended (%s)", self.port.name, why)
        self._close_proc()

    def _close_proc(self) -> None:
        if self.proc is not None:
            fd = getattr(self.proc, "fileno", lambda: None)()
            if fd is not None:
                self.port.unwatch(fd)
            self.proc.close()
            self.proc = None

    def close(self) -> None:
        """The session is going away (UNBIND, link loss, shutdown)."""
        self.closed = True
        self._close_proc()

    # -- program output -----------------------------------------------------
    def on_readable(self) -> None:
        if self.proc is None:
            return
        data = self.proc.read()
        if data is None:
            # The pty can reach end of file a moment before the program
            # has exited: give it up to half a second to say how it ended.
            status = self.proc.poll()
            give_up = time.monotonic() + 0.5
            while status is None and time.monotonic() < give_up:
                time.sleep(0.01)
                status = self.proc.poll()
            self._ended("exit %s" % ("?" if status is None else status))
            self.last_output = self.port.clock()
            return
        if data:
            self.on_output(data)

    def on_output(self, data: bytes) -> None:
        self.vt.feed(data)
        if self.vt.replies and self.proc is not None:
            self.proc.write(bytes(self.vt.replies))
        self.vt.replies.clear()
        self.last_output = self.port.clock()

    # -- 3270 input ---------------------------------------------------------
    def handle(self, inb: ds3270.Inbound) -> Tuple[None, bool]:
        now = self.port.clock()
        self.hold_since = now
        self.last_output = max(self.last_output, now)
        text = self._input_text(inb)
        if text:
            self.clear_input = True
        name = inb.aid_name
        if self.xfer is not None and self.xfer.unanswered():
            log.warning("%s: IND$FILE: CM stopped answering; transfer "
                        "abandoned, back to the terminal", self.port.name)
            self.xfer.result = "abandoned (CM did not answer)"
            self._xfer_done()
            if self._is_ind_file(inb, text):            # a new SEND/RECEIVE
                return self._ind_file(inb, text)
            return None, False
        if self.xfer is not None:                       # CM's frame replies
            self.xfer.on_key(name)
            if self.xfer.finished:
                self._xfer_done()
            return None, False
        if name != "PF13":
            self._watch(False)
        if self.status_msg.startswith("snahost:"):     # a one-off notice
            self.status_msg = ""
            self.status_dirty = True
        if self._is_ind_file(inb, text):
            return self._ind_file(inb, text)
        if name in ("CLEAR", "PA2"):
            self.need_full = True
            return None, False
        if self.state == "ENDED":
            if self.ended_shown:
                return None, True
            self.status_dirty = True        # show why first, then log off
            return None, False
        if name == "PF1":
            self.status_mode = {"keys": "keys2", "keys2": "info"}.get(
                self.status_mode, "keys")
            self.status_dirty = True
            return None, False
        if name in ("PF19", "PF20"):
            self._scroll_by(SCROLL_PAGE if name == "PF19" else -SCROLL_PAGE)
            return None, False
        if self.scroll:                    # any other key: back to live
            self._scroll_by(-self.scroll)
        if self.state == "ASK":
            if name == "PF3":
                return None, True
            if name == "ENTER" and text:
                if DEST_RE.match(text) and not text.startswith("-"):
                    self.dest = text
                    self._say("\r\nConnecting to %s ...\r\n" % text)
                    self._spawn()
                else:
                    self._say("\r\nThat doesn't look like user@host: %r\r\n"
                              % text)
            return None, False
        if name == "PF13":
            self._watch(True)
        keys = self._keys(name, text)
        for i, k in enumerate(keys):
            self.pending_keys.append((now + i * self.cfg.cr_delay, k))
        self._feed_keys(now)
        return None, False

    @staticmethod
    def _is_ind_file(inb: ds3270.Inbound, text: str) -> bool:
        """CM's file transfer (SEND/RECEIVE) types an IND$FILE command, as
        at a mainframe's READY prompt, and presses ENTER."""
        texts = [text] + [t for _, t in inb.fields]
        return any(t.strip().upper().startswith("IND$FILE") for t in texts)

    def _ind_file(self, inb: ds3270.Inbound, text: str):
        """CM's SEND/RECEIVE: run the transfer on this screen, keeping the
        command away from the program."""
        log.info("%s: IND$FILE from %s, cursor=%s, input %r",
                 self.port.name, inb.aid_name, inb.cursor, text)
        cmd = None
        for t in [text] + [t for _, t in inb.fields]:
            cmd = cmd or indfile.parse_command(t)
        if cmd is None or self.state != "RUN":
            for addr, t in inb.fields:
                log.info("%s:   field at %s: %r", self.port.name, addr, t)
            self.status_msg = "snahost: not an IND$FILE command I understand"
            self.status_dirty = True
            return None, False
        self.clear_input = True
        dft = self.cfg.xfer_mode == "dft"
        kind = indfile.DftTransfer if dft else indfile.Transfer
        mode = self.cfg.xfer_msg_close
        if mode == "auto":
            mode = getattr(self.port, "msg_close_auto", "nocd")
        extra = {"msg_close": mode} if dft else {}
        self.xfer = kind(
            cmd, self.dest,
            lambda st, cd=True: self.port.send_3270(
                st, cd=cd, eb=self.cfg.xfer_eb and cd),
            self.port.name, runner=self.cfg.fetch, clock=self.port.clock,
            start_delay=self.cfg.xfer_delay, erase=self.cfg.xfer_erase,
            pad=self.cfg.xfer_pad, query=self.cfg.xfer_query, **extra)
        return None, False

    def _xfer_done(self) -> None:
        """Back to the terminal: redraw it all once CM has the last frame."""
        result = self.xfer.result
        self.xfer = None
        self.status_msg = "snahost: file transfer: %s" % result
        self.status_dirty = True
        self.need_full = True

    def _scroll_by(self, n: int) -> None:
        """PF19/PF20: look back through the lines that scrolled off the
        top.  self.scroll is how many lines back from live the view is."""
        self._keep_view()
        if n > 0 and not self.vt.history:
            self.status_msg = "snahost: nothing has scrolled off yet"
            self.status_dirty = True
            return
        new = max(0, min(len(self.vt.history), self.scroll + n))
        if new != self.scroll:
            self.scroll = new
            self.need_full = True
        self.seen_total = self.vt.history_total
        if self.scroll:
            first = len(self.vt.history) - self.scroll + 1
            self.status_msg = ("Scrollback: lines %d-%d of %d   PF19=back "
                               "PF20=fwd, other keys return" % (
                                   first, first + self.trows - 1,
                                   len(self.vt.history) + self.trows))
        elif self.status_msg.startswith("Scrollback"):
            self.status_msg = ""
        self.status_dirty = True

    def _keep_view(self) -> None:
        """Output that scrolls more lines into history while you look
        back would slide the view; move back with it instead."""
        if self.scroll:
            grown = self.vt.history_total - self.seen_total
            self.scroll = min(len(self.vt.history), self.scroll + grown)
        self.seen_total = self.vt.history_total

    def _view_row(self, r: int) -> list:
        """Row r of what the screen shows while scrolled back."""
        h = self.vt.history
        i = len(h) - self.scroll + r
        return h[i] if i < len(h) else self.vt.buf[i - len(h)]

    def _input_text(self, inb: ds3270.Inbound) -> str:
        for addr, t in inb.fields:
            if self.input_sf <= addr <= self.input_at + 1 or addr == -1:
                return t
        return ""

    def _keys(self, aid: str, text: str) -> List[bytes]:
        data = text.encode("utf-8")
        arrows = "\x1bO" if self.vt.app_cursor else "\x1b["
        special = {
            "PF3": b"\x1b", "PF4": b"\t", "PF5": b"\x1b[Z", "PF6": b"\x04",
            "PF7": (arrows + "A").encode(), "PF8": (arrows + "B").encode(),
            "PF9": b"\x7f", "PF10": (arrows + "D").encode(),
            "PF11": (arrows + "C").encode(), "PA1": b"\x03",
        }
        if aid == "PF12":
            return [ctrl_keys(text)] if text else []
        if aid == "PF13":                         # like ENTER, then watch
            return [data, b"\r"] if data else []
        out = [data] if data else []
        if aid == "ENTER":
            out.append(b"\r")
        elif aid in special:
            out.append(special[aid])
        return out

    def _feed_keys(self, now: float) -> None:
        while self.pending_keys and self.pending_keys[0][0] <= now:
            _, k = self.pending_keys.pop(0)
            if self.proc is not None:
                self.proc.write(k)

    @property
    def use_ge(self) -> bool:
        """Draw box characters with Graphic Escape: 'on', or 'auto' when
        the terminal's Query Reply said it has GE (OS/2 CM does)."""
        if self.cfg.ge != "auto":
            return self.cfg.ge == "on"
        caps = getattr(self.port, "caps", None)
        return bool(caps is not None and caps.graphic_escape)

    def _watch(self, on: bool) -> None:
        """PF13 watch mode: hold the direction and keep drawing, however
        long the program pauses (top, a build), until Attn."""
        if on == self.watching:
            return
        self.watching = on
        if on:
            log.info("%s: watching until Attn", self.port.name)
            self.status_msg = WATCH_MSG
        elif self.status_msg == WATCH_MSG:
            self.status_msg = ""
        self.status_dirty = True

    def on_signal(self) -> None:
        """The Attn key: give the keyboard back now."""
        if self.xfer is not None:
            log.info("%s: SIGNAL (Attn) during a file transfer: ignored",
                     self.port.name)
            return
        log.info("%s: SIGNAL (Attn): unlocking the keyboard", self.port.name)
        self._watch(False)
        if self.port.has_direction:
            self._send(final=True)

    def on_out_of_turn(self) -> None:
        """The 3270 refused a write sent while it had the keyboard (OS/2
        CM does: sense 081B).  Stop doing that, and redraw everything
        next time, since the refused rows never reached the screen."""
        if self.flow == "free":
            log.warning("%s: the terminal refuses writes while it has the "
                        "keyboard; --term-flow free is off for this session",
                        self.port.name)
            self.flow = "lock"
        self.need_full = True

    # -- 3270 output --------------------------------------------------------
    def tick(self) -> None:
        now = self.port.clock()
        self._feed_keys(now)
        if self.proc is not None:
            self.proc.flush()
        if self.xfer is not None:          # the screen belongs to IND$FILE
            self.xfer.tick()
            return
        dirty = bool(self.vt.dirty) or self.need_full or self.status_dirty
        if self.port.has_direction and self.watching:
            if dirty and now - self.last_send >= self.cfg.interval:
                self._send(final=False)
        elif self.port.has_direction:
            busy = (now - self.last_output < self.cfg.quiet
                    or bool(self.pending_keys))
            held_too_long = (self.cfg.max_hold > 0 and self.hold_since
                             is not None
                             and now - self.hold_since >= self.cfg.max_hold)
            if not busy or held_too_long:
                self._send(final=True)
            elif dirty and now - self.last_send >= self.cfg.interval:
                self._send(final=False)
        elif (self.flow == "free" and dirty
              and now - self.last_send >= self.cfg.interval):
            self._send(final=False, unsolicited=True)

    def _send(self, final: bool, unsolicited: bool = False) -> None:
        """One Write (or Erase/Write when a full redraw is due).  final
        unlocks the keyboard and hands the direction to the terminal."""
        now = self.port.clock()
        full = self.need_full
        wcc = 0xC0
        if final or unsolicited:
            wcc |= 0x02                           # keyboard restore
        if final and self.clear_input:
            wcc |= 0x01                           # reset MDT
        if self.vt.bell:
            wcc |= 0x04                           # sound alarm
            self.vt.bell = False
        out = bytearray([self.erase_cmd if full else ds3270.CMD_WRITE, wcc])
        rows = range(self.trows) if full else sorted(self.vt.take_dirty())
        if full:
            self.vt.take_dirty()
        self._keep_view()
        if self.scroll:                    # scrolled back: show the view,
            self.vt.take_dirty()           # not the live rows
            rows = range(self.trows) if full else []
        for r in rows:
            out += row_stream(self.vt, r, self.use_ge,
                              self._view_row(r) if self.scroll else None)
        hidden = bool(self.proc is not None and self.state == "RUN"
                      and self.proc.echo_off())
        if full:
            out += self._frame(hidden)
            self.input_hidden = hidden
        elif final and hidden != self.input_hidden:
            out += bytes([SBA]) + enc_addr(self.input_sf) + bytes(
                [SF, enc_attr(A_NODISP if hidden else 0)])
            self.input_hidden = hidden
        if full or self.status_dirty:
            out += self._status()
            self.status_dirty = False
        if final and self.clear_input and not full:
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes([RA]) + \
                enc_addr(self.end_sf) + b"\x00"
        if final:
            self.clear_input = False
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes([IC])
        self.need_full = False
        self.last_send = now
        if final:
            self.hold_since = None
            if self.state == "ENDED":
                self.ended_shown = True
        self.port.send_3270(bytes(out), cd=final)

    def _frame(self, hidden: bool) -> bytes:
        out = bytearray()
        out += bytes([SBA]) + enc_addr(self.prompt_at) + bytes([SF, enc_attr(
            A_PROT | A_HIGH)]) + "===>".encode(ds3270.EBCDIC)
        out += bytes([SBA]) + enc_addr(self.input_sf) + bytes(
            [SF, enc_attr(A_NODISP if hidden else 0)])
        out += bytes([SBA]) + enc_addr(self.end_sf) + bytes(
            [SF, enc_attr(A_PROT)])
        return bytes(out)

    def _status(self) -> bytes:
        if self.status_msg:
            text = self.status_msg
        elif self.status_mode == "keys2":
            text = KEY_HELP2
        elif self.status_mode == "info":
            text = "%s %s  %dx%d  %s  PF1=keys" % (
                self.applid, self.dest or " ".join(self.cfg.command),
                self.trows, self.cols, self.vt.title)
        else:
            text = KEY_HELP
        text = text[:self.cols - 1].ljust(self.cols - 1)
        return (bytes([SBA]) + enc_addr(self.status_at)
                + bytes([SF, enc_attr(A_PROT), SA, XA_COLOR, TURQUOISE])
                + bytes(to_ebcdic(c) for c in text))


def _default_spawn(argv, rows, cols, term):
    from .ptyproc import PtyProcess
    return PtyProcess(argv, rows, cols, term=term)
