# SPDX-License-Identifier: GPL-3.0-or-later
"""Just enough of the 3270 data stream: build outbound screens, parse
inbound AID/cursor/field data, and render a stream to text for logs/tests.
EBCDIC is code page 037 (US/Canada)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

EBCDIC = "cp037"

# SNA (not channel) command codes
CMD_WRITE = 0xF1
CMD_ERASE_WRITE = 0xF5
CMD_ERASE_WRITE_ALT = 0x7E
CMD_EAU = 0x6F
CMD_WSF = 0xF3

# Orders
SF, SBA, IC, PT, RA, EUA = 0x1D, 0x11, 0x13, 0x05, 0x3C, 0x12
SFE, SA, MF, GE = 0x29, 0x28, 0x2C, 0x08

WCC_RESET_KBD_MDT = 0xC3   # reset, keyboard restore, reset MDT

# Field attribute bits (before graphic encoding)
A_PROT = 0x20
A_NUM = 0x10
A_HIGH = 0x08
A_NODISP = 0x0C
A_MDT = 0x01

AID_NAMES = {0x7D: "ENTER", 0x6D: "CLEAR", 0x6C: "PA1", 0x6E: "PA2",
             0x6B: "PA3", 0x60: "NOAID", 0x88: "SF",
             0xF1: "PF1", 0xF2: "PF2", 0xF3: "PF3", 0xF4: "PF4", 0xF5: "PF5",
             0xF6: "PF6", 0xF7: "PF7", 0xF8: "PF8", 0xF9: "PF9",
             0x7A: "PF10", 0x7B: "PF11", 0x7C: "PF12",
             0xC1: "PF13", 0xC2: "PF14", 0xC3: "PF15", 0xC4: "PF16",
             0xC5: "PF17", 0xC6: "PF18", 0xC7: "PF19", 0xC8: "PF20",
             0xC9: "PF21", 0x4A: "PF22", 0x4B: "PF23", 0x4C: "PF24"}
SHORT_READ_AIDS = {0x6D, 0x6C, 0x6E, 0x6B}

# Graphic Escape (GE X'08' + byte) characters from the APL set, code page
# 310, that EBCDIC 037 lacks: box drawing, half blocks, arrows.  Checked
# against x3270's apl2uc[] table and the published CP310 chart.  OS/2 1.3
# CM reports this set (CGCSGID 963/310) in its Query Reply.
GE_CP310 = {
    "│": 0x85, "─": 0xA2, "└": 0xC4, "┌": 0xC5, "├": 0xC6, "┴": 0xC7,
    "┼": 0xD3, "┘": 0xD4, "┐": 0xD5, "┤": 0xD6, "┬": 0xD7,
    "▌": 0x91, "▐": 0x92, "▀": 0x93, "▄": 0x94, "█": 0x95,
    "○": 0x9D, "⋄": 0x70, "→": 0x8F, "←": 0x9F, "↑": 0x8A, "↓": 0x8B,
    "≤": 0x8C, "≥": 0xAE, "≠": 0xBE,
}
GE_CHARS = {b: ch for ch, b in GE_CP310.items()}

# 6-bit value -> graphic byte, used for 12-bit addresses and attributes
_CODES = bytes.fromhex(
    "40C1C2C3C4C5C6C7C8C94A4B4C4D4E4F"
    "50D1D2D3D4D5D6D7D8D95A5B5C5D5E5F"
    "6061E2E3E4E5E6E7E8E96A6B6C6D6E6F"
    "F0F1F2F3F4F5F6F7F8F97A7B7C7D7E7F")


def enc_addr(a: int) -> bytes:
    """12-bit coded address, or 14-bit binary past 4095 (large screens
    such as 62x160; the terminal's Usable Area reply says it takes both)."""
    if a >= 4096:
        return bytes([(a >> 8) & 0x3F, a & 0xFF])
    return bytes([_CODES[(a >> 6) & 0x3F], _CODES[a & 0x3F]])


def dec_addr(b: bytes) -> int:
    if b[0] & 0xC0 == 0:                     # 14-bit binary
        return ((b[0] & 0x3F) << 8) | b[1]
    return ((b[0] & 0x3F) << 6) | (b[1] & 0x3F)


def enc_attr(attr: int) -> int:
    return _CODES[attr & 0x3F]


class Screen:
    """Builds an Erase/Write data stream (Erase/Write Alternate with
    alt=True: the screen is the alternate size the BIND allowed)."""

    def __init__(self, rows: int = 24, cols: int = 80,
                 wcc: int = WCC_RESET_KBD_MDT, alt: bool = False):
        self.rows, self.cols = rows, cols
        self.out = bytearray([CMD_ERASE_WRITE_ALT if alt else CMD_ERASE_WRITE,
                              wcc])
        self.cursor: Optional[int] = None

    def addr(self, row: int, col: int) -> int:
        return row * self.cols + col

    def field(self, row: int, col: int, attr: int, text: str = "") -> "Screen":
        """Attribute byte at (row, col); text starts at col+1."""
        self.out += bytes([SBA]) + enc_addr(self.addr(row, col))
        self.out += bytes([SF, enc_attr(attr)])
        if text:
            self.out += text.encode(EBCDIC, "replace")
        return self

    def text(self, row: int, col: int, s: str, high: bool = False) -> "Screen":
        return self.field(row, col, A_PROT | (A_HIGH if high else 0), s)

    def input(self, row: int, col: int, length: int,
              hidden: bool = False, cursor: bool = True) -> "Screen":
        self.field(row, col, A_NODISP if hidden else 0)
        if cursor:
            self.cursor = self.addr(row, col + 1)
        end = self.addr(row, col + 1 + length)
        self.out += bytes([SBA]) + enc_addr(end) + bytes([SF, enc_attr(A_PROT)])
        return self

    def encode(self) -> bytes:
        out = bytearray(self.out)
        if self.cursor is not None:
            out += bytes([SBA]) + enc_addr(self.cursor) + bytes([IC])
        return bytes(out)


@dataclass
class Inbound:
    aid: int
    cursor: Optional[int] = None
    fields: List[Tuple[int, str]] = field(default_factory=list)

    @property
    def aid_name(self) -> str:
        return AID_NAMES.get(self.aid, "AID %02X" % self.aid)

    def text(self) -> str:
        return " ".join(t for _, t in self.fields).strip()


def parse_inbound(data: bytes) -> Inbound:
    if not data:
        return Inbound(aid=0x60)
    inb = Inbound(aid=data[0])
    if inb.aid in SHORT_READ_AIDS or len(data) < 3:
        return inb
    inb.cursor = dec_addr(data[1:3])
    i = 3
    while i < len(data):
        if data[i] == SBA and i + 2 < len(data):
            a = dec_addr(data[i + 1:i + 3])
            j = i + 3
            while j < len(data) and data[j] != SBA:
                j += 1
            raw = bytes(b for b in data[i + 3:j] if b >= 0x40)
            inb.fields.append((a, raw.decode(EBCDIC, "replace").rstrip()))
            i = j
        else:                                   # unformatted screen input
            raw = bytes(b for b in data[i:] if b >= 0x40)
            inb.fields.append((-1, raw.decode(EBCDIC, "replace").rstrip()))
            break
    return inb


class ScreenBuffer:
    """A 3270 presentation space that outbound streams are applied to, in
    the order the terminal would: Erase/Write clears it, Write updates it.
    Tracks each position's character and Set Attribute colour/highlight
    (for logs and tests; field attributes show as blanks).  With `alt`
    (rows, cols) it acts like a terminal with an alternate screen size:
    Erase/Write Alternate switches to it, Erase/Write back to the default."""

    def __init__(self, rows: int = 24, cols: int = 80,
                 alt: Optional[Tuple[int, int]] = None):
        self.default, self.alt = (rows, cols), alt
        self._resize(rows, cols)

    def _resize(self, rows: int, cols: int) -> None:
        self.rows, self.cols = rows, cols
        self.size = rows * cols
        self.clear()

    def clear(self) -> None:
        self.chars = [" "] * self.size
        self.color = [0] * self.size
        self.highlight = [0] * self.size
        # field attribute positions: address -> (attribute bits, field
        # colour, field highlight); the bits are A_PROT, A_NODISP and so on
        self.fields: Dict[int, Tuple[int, int, int]] = {}
        self.cursor = 0

    def show_default(self) -> None:
        """Back to the default size, cleared (SSCP-LU text is always shown
        at the default size)."""
        if (self.rows, self.cols) != self.default:
            self._resize(*self.default)
        else:
            self.clear()

    def apply(self, stream: bytes) -> "ScreenBuffer":
        if not stream:
            return self
        i = 0
        if stream[0] in (CMD_ERASE_WRITE, CMD_ERASE_WRITE_ALT):
            if stream[0] == CMD_ERASE_WRITE_ALT and self.alt:
                self._resize(*self.alt)
            elif stream[0] == CMD_ERASE_WRITE and self.alt:
                self._resize(*self.default)
            else:
                self.clear()
            i = 2
        elif stream[0] == CMD_WRITE:
            i = 2
        elif stream[0] in (CMD_EAU, CMD_WSF):
            return self
        else:
            self.clear()                    # plain text (SSCP-LU data)
        size, pos = self.size, 0
        color = hl = 0

        fields = self.fields

        def put(ch: str) -> None:
            nonlocal pos
            self.chars[pos], self.color[pos], self.highlight[pos] = ch, color, hl
            if fields:
                fields.pop(pos, None)
            pos = (pos + 1) % size

        def start_field(attr: int, fcolor: int = 0, fhl: int = 0) -> None:
            nonlocal pos
            put(" ")
            fields[(pos - 1) % size] = (attr & 0x3F, fcolor, fhl)

        while i < len(stream):
            b = stream[i]
            if b == SBA:
                pos = dec_addr(stream[i + 1:i + 3]) % size
                i += 3
            elif b == SF:
                start_field(stream[i + 1] if i + 1 < len(stream) else 0)
                i += 2
            elif b in (SFE, MF):
                n = stream[i + 1] if i + 1 < len(stream) else 0
                if b == SFE:
                    pairs = {stream[j]: stream[j + 1]
                             for j in range(i + 2, min(i + 2 + 2 * n,
                                                       len(stream) - 1), 2)}
                    start_field(pairs.get(0xC0, 0), pairs.get(0x42, 0),
                                pairs.get(0x41, 0))
                i += 2 + 2 * n
            elif b == SA:
                t, v = stream[i + 1], stream[i + 2]
                if t == 0x00:
                    color = hl = 0
                elif t == 0x42:
                    color = v
                elif t == 0x41:
                    hl = v
                i += 3
            elif b == IC:
                self.cursor = pos
                i += 1
            elif b == PT:
                i += 1
            elif b == RA:
                stop = dec_addr(stream[i + 1:i + 3]) % size
                c = stream[i + 3]
                if c == GE:
                    ch, i = GE_CHARS.get(stream[i + 4], "?"), i + 5
                else:
                    ch = bytes([c]).decode(EBCDIC, "replace") if c >= 0x40 else " "
                    i += 4
                while True:
                    put(ch)
                    if pos == stop:
                        break
            elif b == EUA:
                i += 3
            elif b == GE:
                put(GE_CHARS.get(stream[i + 1], "?") if i + 1 < len(stream)
                    else "?")
                i += 2
            else:
                put(bytes([b]).decode(EBCDIC, "replace") if b >= 0x40 else " ")
                i += 1
        return self

    def overlay(self, addr: int, text: str) -> None:
        """Characters the terminal operator typed at addr (from an inbound
        read), shown as the terminal shows them."""
        for k, ch in enumerate(text):
            p = (addr + k) % self.size
            if p in self.fields:
                break
            self.chars[p] = ch

    def cells(self) -> List[List[Tuple[str, int, str]]]:
        """Each row as runs of (text, colour, flags) the way a colour 3270
        draws it: a Set Attribute colour, else the field's extended colour,
        else the base colour of the field type (protected normal blue,
        protected intensified white, unprotected normal green, unprotected
        intensified red).  flags: h intensified, r reverse, u underscore,
        b blink.  Non-display fields come out as blanks."""
        size, fields = self.size, self.fields
        current = None                  # the field in effect at address 0
        if fields:
            current = fields[max(fields)]   # wraps from the last field
        rows: List[List[Tuple[str, int, str]]] = []
        run: List[Tuple[str, int, str]] = []
        text, style = [], None
        for p in range(size):
            if p in fields:
                current = fields[p]
            attr, fcol, fhl = current or (0, 0, 0)
            disp = attr & A_NODISP
            ch = " " if p in fields or disp == A_NODISP else self.chars[p]
            intense = disp == A_HIGH
            col = self.color[p] or fcol
            if not col:
                if current is None:
                    col = 0xF4
                elif attr & A_PROT:
                    col = 0xF7 if intense else 0xF1
                else:
                    col = 0xF2 if intense else 0xF4
            h = self.highlight[p] or fhl
            flags = ("h" if intense else "") + {0xF1: "b", 0xF2: "r",
                                                0xF4: "u"}.get(h, "")
            st = (col & 0x0F, flags)
            if st != style and text:
                run.append(("".join(text), style[0], style[1]))
                text = []
            style = st
            text.append(ch)
            if (p + 1) % self.cols == 0:
                run.append(("".join(text), style[0], style[1]))
                rows.append(run)
                run, text, style = [], [], None
        return rows

    def line(self, row: int) -> str:
        return "".join(self.chars[row * self.cols:(row + 1) * self.cols])

    def text(self) -> str:
        lines = [self.line(r).rstrip() for r in range(self.rows)]
        while lines and not lines[-1]:
            lines.pop()
        return "\n".join(lines)

    def color_at(self, row: int, col: int) -> int:
        return self.color[row * self.cols + col]

    def highlight_at(self, row: int, col: int) -> int:
        return self.highlight[row * self.cols + col]


def render(stream: bytes, rows: int = 24, cols: int = 80) -> str:
    """Interpret an outbound Write/Erase-Write onto a blank buffer."""
    if not stream:
        return ""
    return ScreenBuffer(rows, cols).apply(stream).text()
