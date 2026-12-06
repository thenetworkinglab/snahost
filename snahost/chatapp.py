# SPDX-License-Identifier: GPL-3.0-or-later
"""CHAT: one chat room for every terminal on snahost, offered as an
application at the USS logon: LOGON APPLID(CHAT), or
LOGON APPLID(CHAT) DATA(name) to skip the question about a name.

The half-duplex rules decide how it behaves on an SNA terminal.  The
host may only write while it holds the direction, and OS/2 CM refuses
writes while it has the keyboard (sense 081B).  So, as NEWS does, the
screen is LIVE most of the time: snahost keeps the direction, the
keyboard is locked, and new messages appear as they arrive.  Attn (Esc
on OS/2 CM) hands the keyboard over; ENTER sends what was typed and the
screen goes live again.  A TN3270 emulator has no direction to hand
over, so there the keyboard is always free and messages appear while
you type.

Typed lines starting with / are commands: /NICK name, /ME does
something, /WHO.  PF7/PF8 look back and forward, PF3 leaves.

The room keeps the last few hundred messages in memory only, so someone
who joins sees the recent conversation; nothing is written to disk.
Like NEWS's live frames, each update asks for a definite response and
the next waits for it, so a 9600 bit/s SDLC line is never sent more than
it can carry.
"""
from __future__ import annotations

import logging
import re
import time
import zlib
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple

from . import ds3270, termapp
from .ds3270 import A_HIGH, A_PROT, IC, RA, SBA, SF, enc_addr, enc_attr
from .newsapp import BLUE, GREEN, PINK, RED, TURQ, WHITE, YELLOW, Canvas

log = logging.getLogger("snahost")

KEEP = 500                  # messages the room remembers
NAME_MAX = 12
RSP_TIMEOUT = 10.0          # give up waiting for an update's response
MSG_SECS = 8.0              # how long a one-off message stays on the status line
NAME_COLOURS = (TURQ, YELLOW, RED)   # other people's names (pink is /ME, blue notes)

LIVE_MSG = "LIVE: new messages appear by themselves. Press Attn to type one."
KEYS_SNA = "Type, then ENTER sends. ENTER alone: live. PF7/8 scroll, PF3 leave."
KEYS_TN = "Type, then ENTER sends.  PF7/PF8 scroll   PF3 leave   /NICK /ME /WHO"
HELP = "Commands: /NICK newname   /ME does something   /WHO   (PF3 leaves)"


@dataclass
class Message:
    when: float
    kind: str               # "say", "me" or "note"
    who: str                # who said it (a note: who it is about)
    text: str


class ChatRoom:
    """The one room, shared by every CHAT session."""

    def __init__(self, keep: int = KEEP, wall=time.time):
        self.messages: Deque[Message] = deque(maxlen=keep)
        self.members: List["ChatApp"] = []
        self.wall = wall
        self.version = 0     # goes up with every change: a message or a member

    def names(self) -> List[str]:
        return [m.name for m in self.members if m.name]

    def unique(self, name: str, me: "ChatApp") -> str:
        """name, or name2, name3 ... if someone else already has it."""
        taken = {m.name.upper() for m in self.members
                 if m is not me and m.name}
        base, n = name, 1
        while name.upper() in taken:
            n += 1
            name = base[:NAME_MAX - len(str(n))] + str(n)
        return name

    def _add(self, kind: str, who: str, text: str) -> None:
        self.messages.append(Message(self.wall(), kind, who, text))
        self.version += 1

    def join(self, app: "ChatApp") -> None:
        if app not in self.members:
            self.members.append(app)
        log.info("CHAT: %s (%s) joined", app.name, app.port.name)
        self._add("note", app.name, "%s joined" % app.name)

    def leave(self, app: "ChatApp") -> None:
        if app not in self.members:
            return
        self.members.remove(app)
        if app.name:
            log.info("CHAT: %s (%s) left", app.name, app.port.name)
            self._add("note", app.name, "%s left" % app.name)
        else:
            self.version += 1

    def say(self, app: "ChatApp", text: str, kind: str = "say") -> None:
        self._add(kind, app.name, text)

    def rename(self, app: "ChatApp", new: str) -> None:
        old, app.name = app.name, new
        log.info("CHAT: %s is now %s", old, new)
        self._add("note", new, "%s is now %s" % (old, new))


def clean_name(text: str) -> str:
    """The first word typed, letters, digits, - and _ only, at most
    NAME_MAX characters."""
    word = (text.split() or [""])[0]
    return re.sub(r"[^A-Za-z0-9_-]", "", word)[:NAME_MAX]


def wrap(text: str, first: int, rest: int) -> List[str]:
    """text in lines, the first `first` wide and the others `rest`,
    broken between words where it can be."""
    out: List[str] = []
    text = text.strip()
    while text:
        w = max(1, first if not out else rest)
        if len(text) <= w:
            out.append(text)
            break
        cut = text.rfind(" ", 0, w + 1)
        if cut <= 0:
            cut = w
        out.append(text[:cut].rstrip())
        text = text[cut:].strip()
    return out or [""]


class ChatApp:
    """One terminal's CHAT session.  `port` is the LU session or TN3270
    connection: send_3270(stream, cd, on_done), has_direction,
    screen_size, alt_screen, caps, clock() and name."""
    xfer = None

    def __init__(self, applid: str, port, room: ChatRoom,
                 data: Optional[str] = None, wall=time.time):
        self.applid = applid.upper()
        self.port, self.room, self.wall = port, room, wall
        self.name = ""
        self.wanted = clean_name(data or "")
        self.live = False
        self.top: Optional[int] = None     # looking back: the first line shown
        self.msg = ""
        self.need_full = True
        self.sent: Dict[int, bytes] = {}
        self.sent_status: Optional[Tuple[str, bool]] = None
        self.shown = (-1, "")                # room version and clock drawn
        self.inflight = False
        self.inflight_at = 0.0
        self.pending_final = False
        self.msg_seen, self.msg_at = "", 0.0
        self._layout(24, 80, False)

    @property
    def watching(self) -> bool:
        """LIVE, as the operator console shows it."""
        return self.live and not self.duplex

    @property
    def duplex(self) -> bool:
        return bool(getattr(self.port, "full_duplex", False))

    @property
    def use_ge(self) -> bool:
        caps = getattr(self.port, "caps", None)
        return bool(caps is not None and caps.graphic_escape)

    def _now(self) -> float:
        clock = getattr(self.port, "clock", None)
        return clock() if callable(clock) else time.monotonic()

    def _layout(self, rows: int, cols: int, alt: bool) -> None:
        self.rows, self.cols, self.alt = rows, cols, alt
        self.mrows = rows - 3                    # the messages: rows 1 to rows-3
        self.status_at = (rows - 2) * cols
        self.prompt_at = (rows - 1) * cols
        self.input_sf = self.prompt_at + 5
        self.input_at = self.input_sf + 1
        self.end_sf = rows * cols - 1
        self.erase_cmd = (ds3270.CMD_ERASE_WRITE_ALT if alt
                          else ds3270.CMD_ERASE_WRITE)

    # -- lifecycle ----------------------------------------------------------------
    def start(self) -> None:
        rows, cols = getattr(self.port, "screen_size", (24, 80))
        self._layout(rows, cols, bool(getattr(self.port, "alt_screen", False)))
        self.room.members.append(self)           # in the room, not yet named
        self.room.version += 1
        if self.wanted:
            self._join(self.wanted)
            self._send(final=self.duplex, full=True)
        else:
            self.msg = ("Type a name for the chat and press ENTER (ENTER "
                        "alone: %s)." % self._default_name())
            self._send(final=True, full=True)

    def close(self) -> None:
        self.room.leave(self)

    def _default_name(self) -> str:
        return clean_name(str(getattr(self.port, "name", ""))) or "GUEST"

    def _join(self, name: str) -> None:
        self.name = self.room.unique(name, self)
        self.room.join(self)
        self.live = not self.duplex
        self.msg = "" if self.name == name else (
            "%s was taken: you're %s." % (name, self.name))

    # -- keys -----------------------------------------------------------------
    def on_signal(self) -> None:
        """Attn: hand the keyboard over, to type a message."""
        if not self.live or self.duplex:
            return
        log.info("%s: CHAT: Attn, keyboard to the terminal", self.port.name)
        self.live = False
        if self.inflight:
            self.pending_final = True             # after that update's response
        elif self.port.has_direction:
            self._send(final=True, full=False)

    def on_out_of_turn(self) -> None:
        self.need_full = True

    def handle(self, inb: ds3270.Inbound) -> Tuple[None, bool]:
        aid = inb.aid_name
        text = inb.text().strip()
        self.msg = ""
        if aid == "PF3" or text.upper() in ("/QUIT", "/LOGOFF", "/BYE"):
            return None, True
        if not self.name:                          # the name question
            if aid == "ENTER":
                self._join(clean_name(text) or self._default_name())
                self._send(final=self.duplex, full=True)
            else:
                self.msg = "Type a name and press ENTER, or PF3 to leave."
                self._send(final=True, full=True)
            return None, False
        if aid in ("PF7", "PF8"):
            self._scroll(-1 if aid == "PF7" else 1)
            self._send(final=True, full=False)       # reading: keep the keyboard
            return None, False
        if aid == "CLEAR":
            self._send(final=True, full=True)
            return None, False
        if aid != "ENTER":
            self.msg = KEYS_TN if self.duplex else KEYS_SNA
            self._send(final=True, full=False)
            return None, False
        if text:
            self._command(text)
        self.top = None                             # back to the newest
        if self.duplex:
            self._send(final=True, full=False)
        else:
            self.live = True                        # and wait for the next one
            self._send(final=False, full=False)
        return None, False

    def _command(self, text: str) -> None:
        if not text.startswith("/"):
            self.room.say(self, text)
            return
        word, _, rest = text.partition(" ")
        word, rest = word.upper(), rest.strip()
        if word == "/ME" and rest:
            self.room.say(self, rest, kind="me")
        elif word == "/NICK":
            new = clean_name(rest)
            if not new:
                self.msg = "Usage: /NICK newname (letters and digits, up to %d)." % NAME_MAX
            elif new != self.name:
                self.room.rename(self, self.room.unique(new, self))
        elif word == "/WHO":
            self.msg = "Here: " + ", ".join(self.room.names())
        else:
            self.msg = HELP

    def _scroll(self, step: int) -> None:
        lines = len(self._lines())
        bottom = max(0, lines - self.mrows)
        top = bottom if self.top is None else self.top
        top = max(0, min(bottom, top + step * (self.mrows - 1)))
        self.top = None if top >= bottom else top

    # -- drawing ----------------------------------------------------------------
    def _colour(self, who: str) -> str:
        if who == self.name:
            return WHITE
        return NAME_COLOURS[zlib.crc32(who.upper().encode()) % len(NAME_COLOURS)]

    def _lines(self) -> List[List[Tuple[str, str]]]:
        """Every message as screen lines, each a list of (text, colour)."""
        out: List[List[Tuple[str, str]]] = []
        w = self.cols - 1
        for m in self.room.messages:
            stamp = time.strftime("%H:%M ", time.localtime(m.when))
            if m.kind == "note":
                for i, part in enumerate(wrap("-- " + m.text, w - 6, w - 9)):
                    out.append([(stamp if not i else " " * 9, BLUE), (part, BLUE)])
                continue
            if m.kind == "me":
                head = "* %s " % m.who
            else:
                head = "%s: " % m.who
            indent = 6 + min(len(head), 14)
            parts = wrap(m.text, w - 6 - len(head), w - indent)
            out.append([(stamp, GREEN), (head, PINK if m.kind == "me"
                                         else self._colour(m.who)),
                        (parts[0], PINK if m.kind == "me" else GREEN)])
            for part in parts[1:]:
                out.append([(" " * indent, GREEN),
                            (part, PINK if m.kind == "me" else GREEN)])
        return out

    def _draw(self) -> Canvas:
        cv = Canvas(self.rows - 2, self.cols)
        names = self.room.names()
        cv.put(0, 0, " " * self.cols, WHITE)
        cv.put(0, 1, "SNAHOST CHAT", WHITE)
        here = "%d here: %s" % (len(names), ", ".join(names)) if names \
            else "nobody here yet"
        clock = time.strftime("%H:%M", time.localtime(self.wall()))
        cv.put(0, 15, here[:self.cols - 23], TURQ)
        cv.right(0, self.cols - 1, clock, WHITE)
        lines = self._lines()
        bottom = max(0, len(lines) - self.mrows)
        top = bottom if self.top is None else min(self.top, bottom)
        if not lines:
            cv.put(2, 2, "Nobody has said anything yet.", BLUE)
        for i, line in enumerate(lines[top:top + self.mrows]):
            c = 0
            for text, colour in line:
                cv.put(1 + i, c, text, colour)
                c += len(text)
        return cv

    def _status_text(self) -> str:
        if self.msg:
            return self.msg
        if self.top is not None:
            return "Looking back: PF8 forward, ENTER for the newest."
        if self.duplex:
            return KEYS_TN
        return LIVE_MSG if self.live else KEYS_SNA

    # -- 3270 output --------------------------------------------------------------
    def tick(self) -> None:
        if not self.name or not self.port.has_direction:
            return
        if not (self.live or self.duplex):
            return
        now = self._now()
        if self.msg != self.msg_seen:            # a one-off message: a while
            self.msg_seen, self.msg_at = self.msg, now
        elif self.msg and now - self.msg_at >= MSG_SECS:
            self.msg = self.msg_seen = ""
        if self.inflight:
            if now - self.inflight_at < RSP_TIMEOUT:
                return
            log.warning("%s: CHAT: no response to an update in %.0f s; "
                        "carrying on", self.port.name, RSP_TIMEOUT)
            self.inflight = False
        if self.shown != self._shown_now() or self.sent_status != (
                self._status_text(), self.live and not self.duplex):
            self._send(final=False, full=False, paced=True)

    def _shown_now(self) -> Tuple[int, str]:
        return (self.room.version,
                time.strftime("%H:%M", time.localtime(self.wall())))

    def _done(self, rsp=None) -> None:
        self.inflight = False
        if self.pending_final:
            self.pending_final = False
            if not self.live and self.port.has_direction:
                self._send(final=True, full=False)

    def _send(self, final: bool, full: bool, paced: bool = False) -> None:
        """Erase/Write (full) or Write of the rows that changed.  final
        hands the keyboard and the direction to the terminal; otherwise
        snahost keeps the direction and the keyboard stays locked (LIVE).
        On TN3270 every update restores the keyboard but leaves MDT, so
        what is being typed survives."""
        full = full or self.need_full
        self.shown = self._shown_now()
        cv = self._draw()
        wcc = 0xC0 | (0x02 if final or self.duplex else 0) | (
            0x01 if final else 0)
        out = bytearray([self.erase_cmd if full else ds3270.CMD_WRITE, wcc])
        if full:
            self.sent, self.sent_status = {}, None
        n = len(out)
        for r in range(self.rows - 2):
            rs = termapp.row_stream(cv.vt, r, self.use_ge)
            if full or self.sent.get(r) != rs:
                out += rs
                self.sent[r] = rs
        if full:
            out += bytes([SBA]) + enc_addr(self.prompt_at) + bytes(
                [SF, enc_attr(A_PROT | A_HIGH)]) + "===>".encode(ds3270.EBCDIC)
            out += bytes([SBA]) + enc_addr(self.input_sf) + bytes(
                [SF, enc_attr(0)])
            out += bytes([SBA]) + enc_addr(self.end_sf) + bytes(
                [SF, enc_attr(A_PROT)])
        status = (self._status_text(), self.live and not self.duplex)
        if full or final or status != self.sent_status:
            text = status[0][:self.cols - 1].ljust(self.cols - 1)
            out += (bytes([SBA]) + enc_addr(self.status_at)
                    + bytes([SF, enc_attr(A_PROT), termapp.SA,
                             termapp.XA_COLOR,
                             termapp.YELLOW if status[1]
                             else termapp.TURQUOISE])
                    + bytes(termapp.to_ebcdic(c) for c in text))
            self.sent_status = status
        if final and not full:               # clear what was typed
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes(
                [RA]) + enc_addr(self.end_sf) + b"\x00"
        if final or full:                    # the cursor in the input field
            out += bytes([SBA]) + enc_addr(self.input_at) + bytes([IC])
        self.need_full = False
        if paced and len(out) == n:
            return                           # nothing changed
        if paced:
            self.inflight, self.inflight_at = True, self._now()
            self.port.send_3270(bytes(out), cd=False, on_done=self._done)
        else:
            self.port.send_3270(bytes(out), cd=final)
