# SPDX-License-Identifier: GPL-3.0-or-later
"""IEEE 802.3 framing, IEEE 802.2 LLC frame codec, and an LLC type 2
(connection-oriented) link station.

SNA over a LAN runs on LLC2: SABME/UA to bring the link up, numbered
I-frames (mod 128) carrying SNA PIUs, RR/RNR/REJ supervisory frames for
acknowledgement and flow control, DISC/DM to take it down.  TEST and XID
are type 1 (connectionless) and are handled by the owner of the station.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

log = logging.getLogger("snahost.llc")

# U-frame control bytes with the P/F bit (0x10) cleared
U_UI = 0x03
U_SABME = 0x6F
U_UA = 0x63
U_DISC = 0x43
U_DM = 0x0F
U_FRMR = 0x87
U_XID = 0xAF
U_TEST = 0xE3
U_NAMES = {U_UI: "UI", U_SABME: "SABME", U_UA: "UA", U_DISC: "DISC",
           U_DM: "DM", U_FRMR: "FRMR", U_XID: "XID", U_TEST: "TEST"}

# S-frame first control byte
S_RR = 0x01
S_RNR = 0x05
S_REJ = 0x09
S_NAMES = {S_RR: "RR", S_RNR: "RNR", S_REJ: "REJ"}

BROADCAST = b"\xff" * 6
DIX_SNA_TYPE = 0x80D5   # IBM "ETHERAND_TYPE=D" framing; we don't speak it


def mac_str(b: bytes) -> str:
    return ":".join("%02x" % x for x in b)


def parse_mac(s: str) -> bytes:
    s = s.replace("-", ":").replace(".", "")
    if ":" in s:
        parts = s.split(":")
    else:
        parts = [s[i:i + 2] for i in range(0, len(s), 2)]
    b = bytes(int(p, 16) for p in parts)
    if len(b) != 6:
        raise ValueError("bad MAC address %r" % s)
    return b


def bitswap_mac(b: bytes) -> bytes:
    """Canonical (Ethernet) <-> non-canonical (Token-Ring) bit order."""
    return bytes(int("{:08b}".format(x)[::-1], 2) for x in b)


def nibble_reverse_mac(b: bytes) -> bytes:
    """Reverse the bits within each half-byte (46 -> 26), the rule shown in
    OS/2 EE's ETHERAND help example."""
    rev4 = [int("{:04b}".format(n)[::-1], 2) for n in range(16)]
    return bytes((rev4[x >> 4] << 4) | rev4[x & 0xF] for x in b)


def cm_address_readings(entered: bytes) -> "List[Tuple[str, bytes]]":
    """The wire addresses an address typed into Communications Manager
    could turn into, depending on how its ETHERAND layer converts it."""
    out = []
    for label, mac in (("as entered", entered),
                       ("bits reversed per byte", bitswap_mac(entered)),
                       ("bits reversed per nibble", nibble_reverse_mac(entered))):
        if mac[0] & 1:
            continue                       # would be a group address
        if all(m != mac for _, m in out):
            out.append((label, mac))
    return out


@dataclass
class Frame:
    dst: bytes
    src: bytes
    dsap: int
    ssap: int            # with the C/R bit stripped
    response: bool       # C/R bit: False = command, True = response
    kind: str            # 'I', 'S' or 'U'
    ctrl: int = 0        # U: control w/o P/F; S: S_RR/S_RNR/S_REJ; I: unused
    pf: bool = False
    ns: int = 0
    nr: int = 0
    info: bytes = b""
    # '802.3' (length field + LLC) or DIX type 80D5: '80d5be' / '80d5le'
    # = 2-byte LPDU length (big/little-endian), 1 pad byte, then the LLC.
    encap: str = "802.3"
    pad: int = 0

    def describe(self) -> str:
        cr = "rsp" if self.response else "cmd"
        pf = (" F" if self.response else " P") if self.pf else ""
        if self.kind == "I":
            s = "I %s ns=%d nr=%d%s len=%d" % (cr, self.ns, self.nr, pf,
                                               len(self.info))
        elif self.kind == "S":
            s = "%s %s nr=%d%s" % (S_NAMES.get(self.ctrl, "S?%02x" % self.ctrl),
                                   cr, self.nr, pf)
        else:
            s = "%s %s%s" % (U_NAMES.get(self.ctrl, "U?%02x" % self.ctrl),
                             cr, pf)
            if self.info:
                s += " info=" + self.info.hex()
        tag = "" if self.encap == "802.3" else " [%s]" % self.encap.upper()
        return "%s/%02x -> %s/%02x  %s%s" % (mac_str(self.src), self.ssap,
                                             mac_str(self.dst), self.dsap, s, tag)


def parse(raw: bytes) -> Optional[Frame]:
    """Parse an 802.3 or DIX-80D5 frame carrying 802.2 LLC.
    Returns None for anything else."""
    if len(raw) < 17:
        return None
    etype = int.from_bytes(raw[12:14], "big")
    encap, pad = "802.3", 0
    if etype <= 1500:
        llc = raw[14:14 + etype]   # strips the minimum-frame padding
    elif etype == DIX_SNA_TYPE and len(raw) >= 20:
        avail = len(raw) - 17
        be = int.from_bytes(raw[14:16], "big")
        le = int.from_bytes(raw[14:16], "little")
        if 3 <= be <= avail:
            n, encap = be, "80d5be"
        elif 3 <= le <= avail:
            n, encap = le, "80d5le"
        else:
            return None
        pad = raw[16]
        llc = raw[17:17 + n]
    else:
        return None                # IP, ARP, ...
    if len(llc) < 3:
        return None
    dsap, ssap_cr, c0 = llc[0], llc[1], llc[2]
    f = Frame(dst=raw[0:6], src=raw[6:12], dsap=dsap, ssap=ssap_cr & 0xFE,
              response=bool(ssap_cr & 1), kind="U", encap=encap, pad=pad)
    if c0 & 0x01 == 0:                       # I-frame
        if len(llc) < 4:
            return None
        f.kind, f.ns, f.nr, f.pf = "I", c0 >> 1, llc[3] >> 1, bool(llc[3] & 1)
        f.info = bytes(llc[4:])
    elif c0 & 0x03 == 0x01:                  # S-frame
        if len(llc) < 4:
            return None
        f.kind, f.ctrl, f.nr, f.pf = "S", c0, llc[3] >> 1, bool(llc[3] & 1)
    else:                                    # U-frame
        f.ctrl, f.pf = c0 & ~0x10 & 0xFF, bool(c0 & 0x10)
        f.info = bytes(llc[3:])
    return f


def build(f: Frame) -> bytes:
    if f.kind == "I":
        ctl = bytes([(f.ns << 1) & 0xFE, ((f.nr << 1) & 0xFE) | int(f.pf)])
    elif f.kind == "S":
        ctl = bytes([f.ctrl, ((f.nr << 1) & 0xFE) | int(f.pf)])
    else:
        ctl = bytes([f.ctrl | (0x10 if f.pf else 0)])
    llc = bytes([f.dsap, f.ssap | int(f.response)]) + ctl + f.info
    if f.encap.startswith("80d5"):
        order = "little" if f.encap == "80d5le" else "big"
        raw = (f.dst + f.src + DIX_SNA_TYPE.to_bytes(2, "big")
               + len(llc).to_bytes(2, order) + bytes([f.pad]) + llc)
    else:
        raw = f.dst + f.src + len(llc).to_bytes(2, "big") + llc
    if len(raw) < 60:
        raw += b"\0" * (60 - len(raw))
    return raw


class LinkStation:
    """One LLC2 connection between (local MAC, local SAP) and
    (remote MAC, remote SAP).  Role-neutral: either side may send SABME.

    Deliberately simple: go-back-N on REJ or T1 poll, immediate acks,
    fixed transmit window.  Good enough for a quiet LAN segment.
    """

    T1 = 1.0      # ack / poll timer (s)
    TI = 30.0     # inactivity poll (s)
    N2 = 8        # retries

    def __init__(self, local_mac: bytes, remote_mac: bytes, lsap: int,
                 rsap: int, send_raw: Callable[[bytes], None],
                 clock: Callable[[], float], window: int = 2,
                 name: str = "link"):
        self.local_mac, self.remote_mac = local_mac, remote_mac
        self.lsap, self.rsap = lsap, rsap
        self.send_raw, self.clock = send_raw, clock
        self.window = max(1, min(window, 127))
        self.name = name
        self.state = "DISC"           # DISC, SETUP, NORMAL
        self.encap, self.pad = "802.3", 0   # follows whatever the peer uses
        self.on_up: Callable[[], None] = lambda: None
        self.on_data: Callable[[bytes], None] = lambda b: None
        self.on_down: Callable[[str], None] = lambda why: None
        self.frames_in = self.frames_out = 0
        self._reset_vars()

    # -- state ------------------------------------------------------------
    def _reset_vars(self) -> None:
        self.vs = self.vr = 0
        self.unacked: List[Tuple[int, bytes]] = []
        self.txq: List[bytes] = []
        self.remote_busy = False
        self.rej_sent = False
        self.polling = False
        self.ack_pending = False
        self.t1: Optional[float] = None
        self.retries = 0
        self.ti: Optional[float] = None

    @property
    def up(self) -> bool:
        return self.state == "NORMAL"

    # -- output -----------------------------------------------------------
    def _tx(self, kind: str, ctrl: int = 0, pf: bool = False,
            response: bool = False, ns: int = 0, info: bytes = b"") -> None:
        f = Frame(dst=self.remote_mac, src=self.local_mac, dsap=self.rsap,
                  ssap=self.lsap, response=response, kind=kind, ctrl=ctrl,
                  pf=pf, ns=ns, nr=self.vr, info=info, encap=self.encap,
                  pad=self.pad)
        log.debug("[%s] >> %s", self.name, f.describe())
        self.frames_out += 1
        self.send_raw(build(f))
        if kind in ("I", "S"):
            self.ack_pending = False

    def connect(self) -> None:
        self._reset_vars()
        self.state = "SETUP"
        self._tx("U", U_SABME, pf=True)
        self.t1 = self.clock() + self.T1

    def disconnect(self) -> None:
        if self.state != "DISC":
            self._tx("U", U_DISC, pf=True)
        self.state = "DISC"
        self._reset_vars()

    def send_data(self, info: bytes) -> None:
        self.txq.append(info)
        self._pump()

    def _pump(self) -> None:
        if self.state != "NORMAL":
            return
        while (self.txq and len(self.unacked) < self.window
               and not self.remote_busy and not self.polling):
            info = self.txq.pop(0)
            ns = self.vs
            self.vs = (self.vs + 1) % 128
            self.unacked.append((ns, info))
            self._tx("I", ns=ns, info=info)
            if self.t1 is None:
                self.t1 = self.clock() + self.T1

    def _retransmit(self) -> None:
        for ns, info in self.unacked:
            self._tx("I", ns=ns, info=info)
        self.t1 = self.clock() + self.T1 if self.unacked else None

    def _ack_upto(self, nr: int) -> None:
        outstanding = [ns for ns, _ in self.unacked]
        if nr != self.vs and nr not in outstanding:
            log.warning("[%s] invalid N(R)=%d (V(S)=%d, outstanding=%s)",
                        self.name, nr, self.vs, outstanding)
            return
        progressed = False
        while self.unacked and self.unacked[0][0] != nr:
            self.unacked.pop(0)
            progressed = True
        if progressed:
            self.retries = 0
            self.t1 = None if not self.unacked else self.clock() + self.T1

    def _went_down(self, why: str) -> None:
        was = self.state
        self.state = "DISC"
        self._reset_vars()
        if was != "DISC":
            log.info("[%s] link down: %s", self.name, why)
            self.on_down(why)

    # -- input ------------------------------------------------------------
    def receive(self, f: Frame) -> None:
        self.frames_in += 1
        self.encap, self.pad = f.encap, f.pad
        log.debug("[%s] << %s", self.name, f.describe())
        now = self.clock()
        self.ti = now + self.TI

        if f.kind == "U":
            if f.ctrl == U_SABME:
                reset = self.state == "NORMAL"
                self._reset_vars()
                self.ti = now + self.TI
                self._tx("U", U_UA, pf=f.pf, response=True)
                self.state = "NORMAL"
                log.info("[%s] link %s (remote SABME)", self.name,
                         "reset" if reset else "up")
                self.on_up()
            elif f.ctrl == U_UA:
                if self.state == "SETUP":
                    self._reset_vars()
                    self.ti = now + self.TI
                    self.state = "NORMAL"
                    log.info("[%s] link up (UA)", self.name)
                    self.on_up()
            elif f.ctrl == U_DISC:
                self._tx("U", U_UA if self.state != "DISC" else U_DM,
                         pf=f.pf, response=True)
                self._went_down("remote DISC")
            elif f.ctrl == U_DM:
                self._went_down("remote DM")
            elif f.ctrl == U_FRMR:
                log.warning("[%s] FRMR received, info=%s", self.name,
                            f.info.hex())
                self._went_down("FRMR")
            return

        if self.state != "NORMAL":
            if not f.response and f.pf:
                self._tx("U", U_DM, pf=True, response=True)
            return

        delivered: List[bytes] = []
        polled = not f.response and f.pf          # they want an F=1 answer
        if f.kind == "I":
            self._ack_upto(f.nr)
            if f.ns == self.vr:
                self.vr = (self.vr + 1) % 128
                self.rej_sent = False
                self.ack_pending = True
                delivered.append(f.info)
            elif not self.rej_sent:
                self.rej_sent = True
                log.info("[%s] out of sequence N(S)=%d, want %d: REJ",
                         self.name, f.ns, self.vr)
                self._tx("S", S_REJ, pf=polled, response=True)
                polled = False
        else:
            self._ack_upto(f.nr)
            busy = f.ctrl == S_RNR
            if busy != self.remote_busy:
                log.info("[%s] %s", self.name, "remote busy (RNR)" if busy
                         else "remote ready again")
            self.remote_busy = busy
            if f.ctrl == S_REJ:
                self._retransmit()

        if f.response and f.pf and self.polling:     # answer to our poll
            self.polling = False
            self.retries = 0
            self._retransmit()

        if polled:
            self._tx("S", S_RR, pf=True, response=True)

        # busy with data waiting: poll every T1 until it says RR, instead
        # of waiting for the inactivity poll (TI) to find out
        if self.remote_busy and self.t1 is None and (self.txq
                                                     or self.unacked):
            self.t1 = now + self.T1

        for info in delivered:
            self.on_data(info)
        self._pump()
        if self.ack_pending and self.state == "NORMAL":
            self._tx("S", S_RR, response=True)

    def tick(self) -> None:
        now = self.clock()
        if self.t1 is not None and now >= self.t1:
            self.retries += 1
            if self.retries > self.N2:
                self._went_down("no response after %d retries" % self.N2)
                return
            if self.state == "SETUP":
                self._tx("U", U_SABME, pf=True)
            elif self.state == "NORMAL":
                self.polling = True
                self._tx("S", S_RR, pf=True)
            self.t1 = now + self.T1
        elif (self.state == "NORMAL" and self.t1 is None
              and self.ti is not None and now >= self.ti):
            self.polling = True
            self._tx("S", S_RR, pf=True)
            self.t1 = now + self.T1
            self.ti = now + self.TI
