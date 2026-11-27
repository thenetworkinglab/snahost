# SPDX-License-Identifier: GPL-3.0-or-later
"""SNA path information units as they flow between a boundary function and
a type 2.0 peripheral node: FID2 transmission header, request/response
header, request/response unit.  Plus XID decoding, BIND construction and
sense-code names, so logs read like a trace.

Bit numbering in IBM documents is MSB = bit 0; the masks below follow that.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------- TH (FID2)
MPF_MIDDLE, MPF_LAST, MPF_FIRST, MPF_ONLY = 0, 1, 2, 3


@dataclass
class TH:
    daf: int          # destination local address  (DAF')
    oaf: int          # origin local address       (OAF')
    snf: int          # sequence number
    efi: bool = False  # expedited flow
    mpf: int = MPF_ONLY
    odai: bool = False

    def encode(self) -> bytes:
        b0 = 0x20 | (self.mpf << 2) | (int(self.odai) << 1) | int(self.efi)
        return bytes([b0, 0, self.daf, self.oaf]) + (
            self.snf & 0xFFFF).to_bytes(2, "big")

    @classmethod
    def decode(cls, b: bytes) -> "TH":
        if len(b) < 6 or b[0] >> 4 != 2:
            raise ValueError("not a FID2 TH: %s" % b[:6].hex())
        return cls(daf=b[2], oaf=b[3], snf=int.from_bytes(b[4:6], "big"),
                   efi=bool(b[0] & 1), mpf=(b[0] >> 2) & 3,
                   odai=bool(b[0] & 2))


# ---------------------------------------------------------------- RH
CAT_FMD, CAT_NC, CAT_DFC, CAT_SC = 0, 1, 2, 3
CAT_NAMES = ["FMD", "NC", "DFC", "SC"]


@dataclass
class RH:
    response: bool = False
    cat: int = CAT_FMD
    fi: bool = False
    sdi: bool = False
    bci: bool = True
    eci: bool = True
    dr1: bool = True
    dr2: bool = False
    eri: bool = False   # request: exception response only / response: RTI (negative)
    qri: bool = False
    pi: bool = False
    bbi: bool = False
    ebi: bool = False
    cdi: bool = False
    csi: bool = False
    edi: bool = False
    pdi: bool = False
    cebi: bool = False

    @property
    def negative(self) -> bool:
        return self.response and self.eri

    @property
    def wants_response(self) -> bool:
        """Definite-response request (vs exception-only or no response)."""
        return (not self.response) and (self.dr1 or self.dr2) and not self.eri

    def encode(self) -> bytes:
        b0 = ((int(self.response) << 7) | (self.cat << 5) | (int(self.fi) << 3)
              | (int(self.sdi) << 2) | (int(self.bci) << 1) | int(self.eci))
        b1 = ((int(self.dr1) << 7) | (int(self.dr2) << 5) | (int(self.eri) << 4)
              | (int(self.qri) << 1) | int(self.pi))
        b2 = 0
        if not self.response:
            b2 = ((int(self.bbi) << 7) | (int(self.ebi) << 6)
                  | (int(self.cdi) << 5) | (int(self.csi) << 3)
                  | (int(self.edi) << 2) | (int(self.pdi) << 1)
                  | int(self.cebi))
        return bytes([b0, b1, b2])

    @classmethod
    def decode(cls, b: bytes) -> "RH":
        b0, b1, b2 = b[0], b[1], b[2]
        r = cls(response=bool(b0 & 0x80), cat=(b0 >> 5) & 3,
                fi=bool(b0 & 0x08), sdi=bool(b0 & 0x04),
                bci=bool(b0 & 0x02), eci=bool(b0 & 0x01),
                dr1=bool(b1 & 0x80), dr2=bool(b1 & 0x20),
                eri=bool(b1 & 0x10), qri=bool(b1 & 0x02), pi=bool(b1 & 0x01))
        if not r.response:
            r.bbi, r.ebi, r.cdi = bool(b2 & 0x80), bool(b2 & 0x40), bool(b2 & 0x20)
            r.csi, r.edi, r.pdi, r.cebi = (bool(b2 & 0x08), bool(b2 & 0x04),
                                           bool(b2 & 0x02), bool(b2 & 0x01))
        return r

    def flags(self) -> str:
        out = []
        if self.response:
            out.append("-RSP" if self.eri else "+RSP")
        else:
            out.append("REQ")
            if self.dr1 or self.dr2:
                out.append(("ER" if self.eri else "DR")
                           + ("1" if self.dr1 else "") + ("2" if self.dr2 else ""))
            else:
                out.append("RQN")
        for name in ("fi", "sdi", "bbi", "ebi", "cdi", "qri", "pi"):
            if getattr(self, name):
                out.append(name.upper())
        if not (self.bci and self.eci):
            out.append({(True, False): "FIC", (False, False): "MIC",
                        (False, True): "LIC"}[(self.bci, self.eci)])
        return " ".join(out)


# ---------------------------------------------------------------- RUs
SC_REQ = {0x11: "ACTPU", 0x12: "DACTPU", 0x0D: "ACTLU", 0x0E: "DACTLU",
          0x31: "BIND", 0x32: "UNBIND", 0xA0: "SDT", 0xA1: "CLEAR",
          0xA2: "STSN", 0xA3: "RQR", 0xC0: "CRV"}
DFC_REQ = {0x04: "LUSTAT", 0x05: "RTR", 0x70: "BIS", 0x71: "SBI",
           0x80: "QEC", 0x81: "QC", 0x82: "RELQ", 0x83: "CANCEL",
           0x84: "CHASE", 0xC0: "SHUTD", 0xC1: "SHUTC", 0xC2: "RSHUTD",
           0xC8: "BID", 0xC9: "SIGNAL"}
NS_REQ = {0x810620: "NOTIFY", 0x810681: "INITSELF", 0x810683: "TERMSELF",
          0x41038D: "NMVT"}

# Sense codes we are likely to meet.  (Category/modifier, first 2 bytes.)
SENSE = {
    0x8004: "unrecognized destination",
    0x8009: "LU not active",
    0x800F: "invalid address combination (DAF'/OAF')",
    0x0801: "resource not available",
    0x0805: "session limit exceeded",
    0x0806: "resource unknown",
    0x0812: "insufficient resource",
    0x0815: "function active",
    0x081B: "receiver in transmit mode",
    0x0821: "invalid session parameters",
    0x0835: "invalid parameter",
    0x0857: "SSCP-LU session not active",
    0x1001: "RU data error",
    0x1002: "RU length error",
    0x1003: "function not supported",
    0x1007: "category not supported",
    0x2001: "sequence number error",
    0x2002: "chaining error",
    0x2003: "bracket error",
    0x2004: "direction error",
    0x2005: "data traffic reset",
}


def sense_str(sense: bytes) -> str:
    code = int.from_bytes(sense[:2], "big")
    return "%s (%s)" % (sense.hex().upper(), SENSE.get(code, "?"))


def ru_name(rh: RH, ru: bytes) -> str:
    body = ru[4:] if (rh.response and rh.sdi) else ru
    if rh.cat == CAT_SC and body:
        return SC_REQ.get(body[0], "SC:%02X" % body[0])
    if rh.cat == CAT_DFC and body:
        return DFC_REQ.get(body[0], "DFC:%02X" % body[0])
    if rh.cat == CAT_FMD and rh.fi and len(body) >= 3:
        code = int.from_bytes(body[:3], "big")
        return NS_REQ.get(code, "NS:%06X" % code)
    if rh.cat == CAT_FMD:
        return "data"
    return CAT_NAMES[rh.cat]


@dataclass
class PIU:
    th: TH
    rh: RH
    ru: bytes = b""

    def encode(self) -> bytes:
        return self.th.encode() + self.rh.encode() + self.ru

    @property
    def sense(self) -> Optional[bytes]:
        return self.ru[:4] if self.rh.sdi else None

    def describe(self, redact: bool = False) -> str:
        """One-line summary; redact=True hides the RU bytes (typed secrets)."""
        s = "%s%s %02X->%02X snf=%d %s %s" % (
            "EXP" if self.th.efi else "NOR", " ODAI" if self.th.odai else "",
            self.th.oaf, self.th.daf,
            self.th.snf, ru_name(self.rh, self.ru), self.rh.flags())
        if self.sense:
            s += " sense=" + sense_str(self.sense)
        if self.ru and redact:
            s += " ru=<%d bytes hidden>" % len(self.ru)
        elif self.ru:
            s += " ru=" + (self.ru[:48].hex() + ("..." if len(self.ru) > 48 else ""))
        return s


class Reassembler:
    """Rebuilds BIUs from FID2 segments (MPF != only)."""

    def __init__(self):
        self.parts = {}

    def feed(self, data: bytes) -> Optional[PIU]:
        th = TH.decode(data)
        key = (th.oaf, th.daf, th.efi)
        if th.mpf == MPF_ONLY:
            return PIU(th, RH.decode(data[6:9]), bytes(data[9:]))
        if th.mpf == MPF_FIRST:
            self.parts[key] = [th, bytearray(data[6:])]
            return None
        if key not in self.parts:
            return None
        self.parts[key][1] += data[6:]
        if th.mpf == MPF_LAST:
            first, biu = self.parts.pop(key)
            first.mpf = MPF_ONLY
            return PIU(first, RH.decode(biu[:3]), bytes(biu[3:]))
        return None


# ---------------------------------------------------------------- builders
def positive_response(req: PIU) -> PIU:
    """+RSP to a request: swap addresses, same SNF and flow.  For non-FMD
    (and FMD with FI) the RU echoes the request code."""
    rh = RH(response=True, cat=req.rh.cat, fi=req.rh.fi, dr1=req.rh.dr1,
            dr2=req.rh.dr2, qri=req.rh.qri)
    if req.rh.cat != CAT_FMD:
        ru = req.ru[:1]
    elif req.rh.fi:
        ru = req.ru[:3]
    else:
        ru = b""
    th = TH(daf=req.th.oaf, oaf=req.th.daf, snf=req.th.snf, efi=req.th.efi,
            odai=req.th.odai)
    return PIU(th, rh, ru)


def negative_response(req: PIU, sense: int) -> PIU:
    rh = RH(response=True, cat=req.rh.cat, fi=req.rh.fi, sdi=True,
            dr1=req.rh.dr1, dr2=req.rh.dr2, eri=True)
    th = TH(daf=req.th.oaf, oaf=req.th.daf, snf=req.th.snf, efi=req.th.efi,
            odai=req.th.odai)
    return PIU(th, rh, sense.to_bytes(4, "big") + req.ru[:3])


def sc_rh() -> RH:
    """RH for SSCP/PLU-initiated session control requests: 6B 80 00."""
    return RH(cat=CAT_SC, fi=True, dr1=True)


ACTPU_COLD = bytes([0x11, 0x01, 0x01]) + bytes([0x05, 0, 0, 0, 0, 0x01])
ACTLU_COLD = bytes([0x0D, 0x01, 0x01])
DACTPU = bytes([0x12, 0x01])
DACTLU = bytes([0x0E])
SDT = bytes([0xA0])
UNBIND_NORMAL = bytes([0x32, 0x01])


SLU_CAP = {0x0: "inhibited (sessions can neither be queued nor started)",
           0x1: "disabled (sessions can be queued but not started)",
           0x3: "enabled (sessions can be queued or started)"}
SLU_ENABLED = 0x3


def _find_vector_0c(ru: bytes, start: int) -> Optional[int]:
    """Walk key-length vectors from `start`; return the secondary-LU
    capability nibble of vector X'0C', if present."""
    i = start
    while i + 2 < len(ru):
        key, ln = ru[i], ru[i + 1]
        if key == 0x0C:
            return ru[i + 2] & 0x0F
        i += 2 + ln
    return None


def actlu_slu_capability(ru: bytes) -> Optional[int]:
    """From RSP(ACTLU) (SNA Formats GA27-3136-8 p.5.2-3, 8-4/8-5): after the
    3-byte header come control vector X'00' (fixed 5 bytes, no length
    byte) and X'0C' (LU-LU session services capabilities).  A short
    response means defaults: the LU can act as a secondary LU."""
    if len(ru) <= 3:
        return SLU_ENABLED
    i = 3
    if ru[i] == 0x00:
        i += 5
    return _find_vector_0c(ru, i)


def notify_slu_capability(ru: bytes) -> Optional[int]:
    """From NOTIFY X'810620' + NOTIFY vector X'0C' (p.5.1-21)."""
    return _find_vector_0c(ru, 3)


def build_bind(plu_name: str, rows: int = 24, cols: int = 80,
               ext_ds: bool = False, query_size: bool = False) -> bytes:
    """Non-negotiable BIND for an LU type 2 (3270 display) session.
    Same shape as the classic SNX32702 / D4B32782 logmode:
    FM/TS profile 3, PRIPROT B1, SECPROT 90, COMPROT 3080, RUSIZES 8585,
    no pacing, PSERVIC 02000000000018500000 7E00 (24x80).
    ext_ds sets the high bit of PSERVIC byte 1 (02800000...), as in the
    NSX32702 logmode: extended data stream, so the terminal accepts
    Write Structured Field, including Read Partition Query.
    rows x cols other than 24x80 is the alternate size (screen size
    X'7F', as SNX32705 does for 27x132).  query_size: screen size X'03',
    default 24x80 and the alternate whatever the terminal's Query Reply
    says (the D4A32XX3-style "any model" logmode); needs ext_ds."""
    ru = bytearray([0x31, 0x01, 0x03, 0x03, 0xB1, 0x90, 0x30, 0x80,
                    0x00, 0x00, 0x85, 0x85, 0x00, 0x00])
    if query_size:
        ru += bytes([0x02, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x03, 0])
    elif (rows, cols) == (24, 80):
        ru += bytes([0x02, 0, 0, 0, 0, 0, 0x18, 0x50, 0, 0, 0x7E, 0])
    else:      # default 24x80, alternate as given
        ru += bytes([0x02, 0, 0, 0, 0, 0, 0x18, 0x50, rows, cols, 0x7F, 0])
    if ext_ds:
        ru[15] |= 0x80                          # PSERVIC byte 1
    ru += b"\x00"                               # cryptography: none
    name = plu_name.upper().encode("cp037")[:8]
    ru += bytes([len(name)]) + name             # primary LU name
    ru += b"\x00"                               # no user data
    return bytes(ru)


# ---------------------------------------------------------------- XID
XID_FORMATS = {0: "fixed", 1: "variable(1)", 2: "variable(2)", 3: "variable(3)"}


XID3_STATES = {0: "states not supported", 1: "negotiation proceeding",
               2: "pre-negotiation", 3: "non-activation"}
XID3_ROLES = {0: "secondary", 1: "primary", 2: "reserved", 3: "negotiable"}


def parse_xid3(info: bytes) -> Optional[dict]:
    """XID format 3 (GA27-3136-8 pp.2-4..2-7)."""
    if len(info) < 29 or info[0] >> 4 != 3:
        return None
    b8, b9, b19 = info[8], info[9], info[19]
    d = {"node_type": info[0] & 0x0F,
         "nodeid": int.from_bytes(info[2:6], "big"),
         "init_self_ok": not b8 & 0x80,
         "bind_ok": not b8 & 0x40,
         "state": (b9 >> 2) & 3,
         "abm": bool(b19 & 0x40),
         "role": (b19 >> 4) & 3,
         "tws": bool(b19 & 0x01),
         "max_btu": int.from_bytes(info[21:23], "big") & 0x7FFF,
         "max_iframes": info[27] & 0x7F,
         "vectors": [], "cp_name": "", "als_name": "", "errors": []}
    i = 18 + info[18]
    while i + 1 < len(info):
        key, ln = info[i], info[i + 1]
        data = info[i + 2:i + 2 + ln]
        d["vectors"].append((key, info[i:i + 2 + ln]))
        if key == 0x0E and data:
            name = data[1:].decode("cp037", "replace")
            if data[0] == 0xF4:
                d["cp_name"] = name
            elif data[0] == 0xF7:
                d["als_name"] = name
        elif key == 0x22:
            d["errors"].append(data.hex())
        i += 2 + ln
    return d


def describe_xid(info: bytes) -> str:
    if not info:
        return "null XID"
    if info[0] == 0x81 and len(info) >= 3:
        cls = {1: "type 1", 3: "type 1+2"}.get(info[1], "class %02x" % info[1])
        return "IEEE 802.2 basic XID (%s, rw=%d)" % (cls, info[2] >> 1)
    fmt, ptype = info[0] >> 4, info[0] & 0x0F
    s = "SNA XID format %d node type %s" % (
        fmt, {1: "1", 2: "2", 4: "4/5 (subarea)"}.get(ptype, "?%d" % ptype))
    if len(info) >= 6:
        nodeid = int.from_bytes(info[2:6], "big")
        s += " IDBLK=%03X IDNUM=%05X" % (nodeid >> 20, nodeid & 0xFFFFF)
    x = parse_xid3(info)
    if x:
        s += (" CP=%s ALS=%s state=%s role=%s %s maxBTU=%d rw=%d%s%s"
              % (x["cp_name"] or "-", x["als_name"] or "-",
                 XID3_STATES[x["state"]], XID3_ROLES[x["role"]],
                 "ABM" if x["abm"] else "NRM", x["max_btu"], x["max_iframes"],
                 "" if x["init_self_ok"] else " no-INIT-SELF",
                 (" NEGOTIATION-ERROR " + ",".join(x["errors"]))
                 if x["errors"] else ""))
    return s


def build_xid3(node_type: int, nodeid: int, cp_name: str, als_name: str,
               product_cv: bytes = b"", state: int = 1, role: int = 3,
               max_btu: int = 1417, rw: int = 7) -> bytes:
    """XID format 3 for an ABM (LAN) link, shaped like the one OS/2 1.3 EE
    Communications Manager sends: no network ID on the CP name."""
    b = bytearray([0x30 | (node_type & 0x0F), 0])
    b += nodeid.to_bytes(4, "big") + b"\0\0"
    b += bytes([0x30, (state & 3) << 2])        # INIT-SELF and BIND welcome
    b += b"\0" * 7 + b"\x01"                    # reserved, DLC type
    b += bytes([0x0B, 0x40 | ((role & 3) << 4) | 0x01, 0])
    b += (max_btu & 0x7FFF).to_bytes(2, "big")
    b += bytes([0, 0, 0, 0, rw & 0x7F, 0])
    for kind, name in ((0xF4, cp_name), (0xF7, als_name)):
        n = name.upper().encode("cp037")[:17]
        b += bytes([0x0E, 1 + len(n), kind]) + n
    b += product_cv
    b[1] = len(b)
    return bytes(b)


def xid_nodeid(info: bytes) -> Optional[int]:
    if len(info) >= 6 and info[0] != 0x81:
        return int.from_bytes(info[2:6], "big")
    return None


def build_xid0(node_type: int = 4, idblk: int = 0x000,
               idnum: int = 0x00001) -> bytes:
    nodeid = ((idblk & 0xFFF) << 20) | (idnum & 0xFFFFF)
    return bytes([node_type & 0x0F, 0]) + nodeid.to_bytes(4, "big")


IEEE_XID_CLASS2 = bytes([0x81, 0x03, 0x02 << 1])   # type 1+2, rw=2
