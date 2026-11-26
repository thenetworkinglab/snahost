# SPDX-License-Identifier: GPL-3.0-or-later
"""3270 capability probe: the Read Partition Query and a decoder for the
Query Reply structured fields the terminal sends back (inbound AID X'88').

The reply tells us what the emulator can do: colours, highlighting,
character sets (graphic escape), screen sizes, and whether it supports
DFT file transfer (the DDM reply, used by IND$FILE).  The decoders are
deliberately forgiving: anything not understood is logged in hex."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

EBCDIC = "cp037"

CMD_WSF = 0xF3                 # Write Structured Field (SNA command code)
AID_SF = 0x88                  # inbound structured field

# WSF, then one structured field: length 0005, Read Partition (01),
# partition ID FF (query is not partition-specific), type 02 = Query.
READ_PARTITION_QUERY = bytes([CMD_WSF, 0x00, 0x05, 0x01, 0xFF, 0x02])

QCODES = {
    0x80: "Summary", 0x81: "Usable Area", 0x82: "Image",
    0x84: "Alphanumeric Partitions", 0x85: "Character Sets", 0x86: "Color",
    0x87: "Highlighting", 0x88: "Reply Modes", 0x8A: "Field Validation",
    0x8B: "MSR Control", 0x8C: "Field Outlining",
    0x8E: "Partition Characteristics", 0x8F: "OEM Auxiliary Device",
    0x90: "Format Presentation", 0x91: "DBCS-Asia",
    0x92: "Save/Restore Format", 0x95: "Distributed Data Management",
    0x96: "Storage Pools", 0x97: "Document Interchange Architecture",
    0x98: "Data Chaining", 0x99: "Auxiliary Device", 0x9A: "3270 IPDS",
    0x9C: "Product Defined Data Stream", 0x9D: "Anomaly Implementation",
    0x9E: "IBM Auxiliary Device", 0x9F: "Begin/End of File",
    0xA0: "Device Characteristics", 0xA1: "RPQ Names", 0xA2: "Data Streams",
    0xA6: "Implicit Partition", 0xA7: "Paper Feed Techniques",
    0xA8: "Transparency", 0xA9: "Settable Printer Characteristics",
    0xAA: "IOCA Auxiliary Device", 0xAB: "Cooperative Proc. Requestor",
    0xB0: "Segment", 0xB1: "Procedure", 0xB2: "Line Type", 0xB3: "Port",
    0xB4: "Graphic Color", 0xB5: "Extended Drawing Routine",
    0xB6: "Graphic Symbol Sets", 0xFF: "Null",
}

COLORS = {0x00: "default", 0xF0: "neutral", 0xF1: "blue", 0xF2: "red",
          0xF3: "pink", 0xF4: "green", 0xF5: "turquoise", 0xF6: "yellow",
          0xF7: "white", 0xF8: "black", 0xF9: "deep blue", 0xFA: "orange",
          0xFB: "purple", 0xFC: "pale green", 0xFD: "pale turquoise",
          0xFE: "grey", 0xFF: "white"}

HIGHLIGHTS = {0x00: "default", 0xF0: "normal", 0xF1: "blink",
              0xF2: "reverse", 0xF4: "underscore", 0xF8: "intensify"}

REPLY_MODES = {0x00: "field", 0x01: "extended field", 0x02: "character"}


def _u16(b: bytes, i: int) -> int:
    return int.from_bytes(b[i:i + 2], "big") if len(b) >= i + 2 else 0


@dataclass
class Capabilities:
    replies: List[Tuple[int, bytes]] = field(default_factory=list)
    colors: List[str] = field(default_factory=list)
    highlights: List[str] = field(default_factory=list)
    reply_modes: List[str] = field(default_factory=list)
    default_size: Optional[Tuple[int, int]] = None      # (rows, cols)
    alternate_size: Optional[Tuple[int, int]] = None
    usable_area: Optional[Tuple[int, int]] = None        # (rows, cols)
    graphic_escape: Optional[bool] = None
    ddm: Optional[Tuple[int, int]] = None                # (in, out) limits
    lines: List[str] = field(default_factory=list)       # human readable

    def summary(self) -> str:
        parts = []
        if self.alternate_size:
            parts.append("alt %dx%d" % self.alternate_size)
        if self.colors:
            parts.append("%d colours" % len([c for c in self.colors
                                             if c != "default"]))
        short = {"reverse": "rev", "underscore": "uscore", "intensify": "int"}
        hl = [short.get(h, h) for h in self.highlights
              if h not in ("default", "normal")]
        if hl:
            parts.append("/".join(hl))
        if self.graphic_escape is not None:
            parts.append("GE " + ("yes" if self.graphic_escape else "no"))
        parts.append("DFT " + ("yes" if self.ddm else "no"))
        return ", ".join(parts)


def split_structured_fields(data: bytes) -> List[Tuple[int, bytes]]:
    """Inbound structured fields after the AID: [(qcode, body)].  Only
    Query Replies (ID X'81') are returned; others are reported as
    (-ID, body)."""
    out: List[Tuple[int, bytes]] = []
    i = 0
    while i + 3 <= len(data):
        n = _u16(data, i)
        if n == 0:                       # zero length = rest of the data
            n = len(data) - i
        if n < 3:
            break
        sf = data[i:i + n]
        if sf[2] == 0x81 and len(sf) >= 4:
            out.append((sf[3], bytes(sf[4:])))
        else:
            out.append((-sf[2], bytes(sf[3:])))
        i += n
    return out


def decode(data: bytes) -> Capabilities:
    """data: an inbound stream starting with AID X'88', or just the
    structured fields that follow it."""
    if data[:1] == bytes([AID_SF]):
        data = data[1:]
    caps = Capabilities()
    for qcode, b in split_structured_fields(data):
        if qcode < 0:
            caps.lines.append("structured field ID %02X (not a query reply): %s"
                              % (-qcode, b.hex()))
            continue
        caps.replies.append((qcode, b))
        name = QCODES.get(qcode, "QCODE %02X" % qcode)
        try:
            text = _describe(caps, qcode, b)
        except (IndexError, ValueError):
            text = None
        caps.lines.append("%s (%02X): %s" % (name, qcode, text or b.hex()))
        if text and qcode not in (0x80,):
            caps.lines.append("    raw %s" % b.hex())
    return caps


def _describe(caps: Capabilities, qcode: int, b: bytes) -> Optional[str]:
    if qcode == 0x80:                                  # Summary
        return ", ".join(QCODES.get(q, "%02X" % q) for q in b)
    if qcode == 0x81:                                  # Usable Area
        w, h = _u16(b, 2), _u16(b, 4)
        caps.usable_area = (h, w)
        addr = {1: "12/14-bit", 3: "12/14/16-bit"}.get(b[0] & 0x0F,
                                                       "flags %02X" % b[0])
        s = "%d cols x %d rows, %s addressing" % (w, h, addr)
        if len(b) >= 19:
            s += ", cell %dx%d, buffer %d" % (b[15], b[16], _u16(b, 17))
        return s
    if qcode == 0xA6:                                  # Implicit Partition
        i = 2
        while i + 2 <= len(b):
            n, pid = b[i], b[i + 1]
            if n < 2:
                break
            if pid == 0x01 and n >= 11:
                wd, hd = _u16(b, i + 3), _u16(b, i + 5)
                wa, ha = _u16(b, i + 7), _u16(b, i + 9)
                caps.default_size, caps.alternate_size = (hd, wd), (ha, wa)
            i += n
        if caps.default_size:
            return "default %dx%d, alternate %dx%d (rows x cols)" % (
                caps.default_size + caps.alternate_size)
        return None
    if qcode == 0x86:                                  # Color
        np_ = b[1]
        pairs = [(b[2 + 2 * k], b[3 + 2 * k]) for k in range(np_)
                 if 3 + 2 * k < len(b)]
        caps.colors = [COLORS.get(cav, "%02X" % cav) for cav, _ in pairs]
        return "%d pairs: %s" % (np_, ", ".join(
            "%s=%s" % (COLORS.get(cav, "%02X" % cav), COLORS.get(c, "%02X" % c))
            for cav, c in pairs))
    if qcode == 0x87:                                  # Highlighting
        np_ = b[0]
        pairs = [(b[1 + 2 * k], b[2 + 2 * k]) for k in range(np_)
                 if 2 + 2 * k < len(b)]
        caps.highlights = [HIGHLIGHTS.get(v, "%02X" % v) for v, _ in pairs]
        return ", ".join(caps.highlights)
    if qcode == 0x88:                                  # Reply Modes
        caps.reply_modes = [REPLY_MODES.get(m, "%02X" % m) for m in b]
        return ", ".join(caps.reply_modes)
    if qcode == 0x85:                                  # Character Sets
        caps.graphic_escape = bool(b[0] & 0x80)
        s = "graphic escape %s, flags %02X %02X, cell %dx%d" % (
            "yes" if caps.graphic_escape else "no", b[0], b[1], b[2], b[3])
        if len(b) > 8 and b[8]:
            dl = b[8]
            for k in range(9, len(b) - dl + 1, dl):
                d = b[k:k + dl]
                s += "; set %d LCID %02X" % (d[0], d[2])
                if dl >= 7:
                    s += " CGCSGID %d/%d" % (_u16(d, dl - 4), _u16(d, dl - 2))
        return s
    if qcode == 0x95:                                  # DDM (IND$FILE DFT)
        caps.ddm = (_u16(b, 2), _u16(b, 4))
        return "file transfer (DFT): inbound limit %d, outbound limit %d" \
            % caps.ddm
    if qcode == 0xA1:                                  # RPQ Names
        if len(b) > 8:
            rpql = b[8]
            name = b[9:8 + rpql].decode(EBCDIC, "replace")
            return "device %s model %s, %r" % (b[0:4].hex(), b[4:8].hex(), name)
        return None
    return None
