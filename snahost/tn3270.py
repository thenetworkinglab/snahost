# SPDX-License-Identifier: GPL-3.0-or-later
"""TN3270: the same applications (SNAHOST, the SSH gateway, NEWS) for any
TN3270 emulator (x3270, c3270, wc3270, Vista, Mocha, PCOMM's telnet) over
TCP, for those not running SNA over 802.2.

Plain TN3270 (RFC 1576): Telnet TERMINAL-TYPE, then BINARY and
END-OF-RECORD both ways; each 3270 data stream is one record ending in
IAC EOR, with 0xFF bytes doubled.  The terminal type gives the screen
size (IBM-3278-2 is 24x80, -3 32x80, -4 43x80, -5 27x132); an -E type
(extended) is asked for a Query Reply, for colours and box drawing.
Telnet Interrupt Process (or Break) is the 3270's Attn key.

There is no half-duplex direction here: snahost may write whenever it
likes, so `has_direction` is always true and NEWS stays live while you
type.  Each connection starts at the USS logon screen.
"""
from __future__ import annotations

import logging
import re
import socket
from typing import List, Optional, Tuple

from . import ds3270, query
from .ds3270 import Screen
from .host import parse_logon

log = logging.getLogger("snahost")

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
IP, BRK, EOR = 244, 243, 239
OPT_BINARY, OPT_TTYPE, OPT_EOR = 0, 24, 25
TTYPE_IS, TTYPE_SEND = 0, 1

MODELS = {"2": (24, 80), "3": (32, 80), "4": (43, 80), "5": (27, 132)}
NEGOTIATE_WAIT = 10.0         # seconds to become a 3270 before giving up
QUERY_WAIT = 3.0
# The same commands as a channel-attached 3270 takes them.  Older TN3270
# clients written for VM and MVS TCP/IP, such as IBM TCP/IP 2.0 for OS/2's
# tn3270 and PMANT, know only these and show a blank screen for the SNA
# codes; x3270 and most later emulators take either.
CHANNEL_CODES = {0xF1: 0x01, 0xF5: 0x05, 0x7E: 0x0D, 0x6F: 0x0F,
                 0xF3: 0x11, 0xF2: 0x02, 0xF6: 0x06, 0x6E: 0x0E}
NOT_3270 = (b"\r\nsnahost: this is a TN3270 server. Connect with a 3270 "
            b"emulator such as x3270, c3270 or wc3270.\r\n")


def model_size(ttype: str) -> Tuple[Tuple[int, int], bool]:
    """((rows, cols), extended) for a terminal type such as IBM-3278-4-E."""
    m = re.match(r"IBM-327[89]-(\d)(-E)?$", ttype.upper())
    if m:
        return MODELS.get(m.group(1), (24, 80)), bool(m.group(2))
    return (24, 80), ttype.upper() == "IBM-DYNAMIC"


def channel(record: bytes) -> bytes:
    """A record with its SNA command code swapped for the channel one."""
    if record and record[0] in CHANNEL_CODES:
        return bytes([CHANNEL_CODES[record[0]]]) + record[1:]
    return record


def basic(stream: bytes) -> bytes:
    """A Write or Erase/Write for a terminal without the extended data
    stream (a TN3270 type with no -E, such as IBM-3278-2): Set Attribute
    orders, colour and highlighting, are dropped.  Older emulators like
    IBM TCP/IP 2.0 for OS/2's reject the whole screen otherwise."""
    if len(stream) < 2 or stream[0] == ds3270.CMD_WSF:
        return stream
    out, i, n = bytearray(stream[:2]), 2, len(stream)
    while i < n:
        b = stream[i]
        step = {ds3270.SF: 2, ds3270.SBA: 3, ds3270.EUA: 3, ds3270.RA: 4,
                ds3270.GE: 2, ds3270.SA: 3}.get(b, 1)
        if b in (ds3270.SFE, ds3270.MF) and i + 1 < n:
            step = 2 + 2 * stream[i + 1]
        if b == ds3270.RA and i + 3 < n and stream[i + 3] == ds3270.GE:
            step = 5
        if b != ds3270.SA:
            out += stream[i:i + step]
        i += step
    return bytes(out)


def escape(record: bytes) -> bytes:
    """One 3270 record for the wire: 0xFF doubled, then IAC EOR."""
    return record.replace(b"\xff", b"\xff\xff") + bytes([IAC, EOR])


class TnServer:
    def __init__(self, host, bind: str = "127.0.0.1", port: int = 2323,
                 channel: bool = False):
        self.host = host
        self.channel = channel        # send channel command codes
        self.sock = socket.socket(socket.AF_INET6 if ":" in bind
                                  else socket.AF_INET)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bind, port))
        self.sock.listen(8)
        self.sock.setblocking(False)
        self.bind, self.port = bind, self.sock.getsockname()[1]
        self.sessions: List["TnSession"] = []
        self.count = 0
        host.tn = self
        host.watch(self.sock.fileno(), self._accept)

    def _accept(self) -> None:
        try:
            conn, addr = self.sock.accept()
        except (BlockingIOError, InterruptedError):
            return
        self.count += 1
        self.sessions.append(TnSession(self, conn, addr, "TN%d" % self.count))

    def tick(self) -> None:
        for s in list(self.sessions):
            s.tick()

    def close(self) -> None:
        for s in list(self.sessions):
            s.close("snahost is shutting down")
        self.host.unwatch(self.sock.fileno())
        self.sock.close()


class TnSession:
    """One TN3270 connection.  It is also the `port` the applications
    talk to, as an SNA LU session is: send_3270(), has_direction,
    screen_size, alt_screen, caps, clock(), watch(), name ..."""
    full_duplex = True
    has_direction = True
    direction_ours = False            # for the console: never X SYSTEM
    slu_cap = None
    msg_close_auto = "cd"             # TN3270 emulators answer the Close

    def __init__(self, server: TnServer, sock: socket.socket, addr,
                 name: str):
        self.server, self.host = server, server.host
        self.cfg = self.host.cfg
        self.sock, self.name = sock, name
        self.peer = "%s:%d" % (addr[0], addr[1])
        sock.settimeout(2.0)          # sends; reads only when readable
        self.phase = "NEGOTIATE"      # NEGOTIATE QUERY USS DATA CLOSED
        self.ttype = ""
        self.acked = set()            # the options the client agreed to
        self.answered = set()         # options we have refused already
        self.tel = "data"             # Telnet parser state
        self.sub = bytearray()
        self.record = bytearray()
        self.screen_size: Tuple[int, int] = (24, 80)
        self.alt_screen = False
        self.extended = False         # the type said -E: colour and the rest
        self.caps: Optional[query.Capabilities] = None
        self.applid = ""
        self.logon_data: Optional[str] = None
        self.app = None
        self.aid_count = 0
        self.mirror = ds3270.ScreenBuffer() if self.host.observed else None
        self.mirror_version = 0
        self.deadline: Optional[float] = self.clock() + NEGOTIATE_WAIT
        log.info("%s: TN3270 connection from %s", name, self.peer)
        self.host.watch(sock.fileno(), self._readable)
        self._out(bytes([IAC, DO, OPT_TTYPE]))

    # -- what the applications need (the "port") -----------------------------
    @property
    def state(self) -> str:
        """The phase as an LU state, for the operator console."""
        return {"USS": "ACTIVE", "DATA": "DATA"}.get(self.phase,
                                                     "ACTLU_SENT")

    @property
    def input_hidden(self) -> bool:
        return bool(getattr(self.app, "secret_input", False))

    def clock(self) -> float:
        return self.host.clock()

    def watch(self, fd: int, cb) -> None:
        self.host.watch(fd, cb)

    def unwatch(self, fd: int) -> None:
        self.host.unwatch(fd)

    def session_info(self):
        return {"applid": self.applid, "terminal": self.ttype,
                "peer": self.peer, "screen": "%dx%d" % self.screen_size,
                **({"3270": self.caps.summary()} if self.caps else {})}

    def send_3270(self, stream: bytes, cd: bool = True,
                  eb: bool = False, on_done=None) -> None:
        """One 3270 data stream as a record.  cd and eb are SNA's; here
        the keyboard is unlocked by the WCC alone.  on_done is called as
        soon as the record is on its way (TCP paces it)."""
        if self.mirror is not None:
            self.mirror.alt = self.screen_size if self.alt_screen else None
            self.mirror.apply(stream)
            self.mirror_version += 1
        if self.cfg.show_screens:
            log.info("%s screen out:\n%s", self.name,
                     ds3270.render(stream, *self.screen_size))
        self._record(stream)
        if on_done is not None:
            on_done(None)

    # -- the socket ---------------------------------------------------------
    def _record(self, stream: bytes) -> None:
        if not self.extended:
            stream = basic(stream)
        self._out(escape(channel(stream) if self.server.channel else stream))

    def _out(self, data: bytes) -> None:
        if self.phase == "CLOSED":
            return
        try:
            self.sock.sendall(data)
            self.host.bytes_out += len(data)
        except OSError as e:
            self.close("send failed: %s" % e)

    def _readable(self) -> None:
        try:
            data = self.sock.recv(16384)
        except (BlockingIOError, InterruptedError, socket.timeout):
            return
        except OSError as e:
            return self.close(str(e))
        if not data:
            return self.close("closed by the client")
        self.host.bytes_in += len(data)
        self._telnet(data)

    def _telnet(self, data: bytes) -> None:
        for b in data:
            st = self.tel
            if st == "data":
                if b == IAC:
                    self.tel = "iac"
                elif self.phase in ("QUERY", "USS", "DATA"):
                    self.record.append(b)
            elif st == "iac":
                self.tel = "data"
                if b == IAC:
                    self.record.append(IAC)
                elif b == EOR:
                    rec, self.record = bytes(self.record), bytearray()
                    if self.phase != "CLOSED":
                        self._on_record(rec)
                elif b in (WILL, WONT, DO, DONT):
                    self.tel = b
                elif b == SB:
                    self.tel, self.sub = "sb", bytearray()
                elif b in (IP, BRK):
                    self._attn()
            elif st in (WILL, WONT, DO, DONT):
                self.tel = "data"
                self._option(st, b)
            elif st == "sb":
                if b == IAC:
                    self.tel = "sb_iac"
                else:
                    self.sub.append(b)
            elif st == "sb_iac":
                if b == SE:
                    self.tel = "data"
                    self._subneg(bytes(self.sub))
                else:
                    self.sub.append(b)
                    self.tel = "sb"
            if self.phase == "CLOSED":
                return

    # -- negotiation ----------------------------------------------------------
    def _option(self, cmd: int, opt: int) -> None:
        if cmd == WILL and opt == OPT_TTYPE:
            self._out(bytes([IAC, SB, OPT_TTYPE, TTYPE_SEND, IAC, SE]))
        elif cmd in (WILL, DO) and opt in (OPT_EOR, OPT_BINARY):
            self.acked.add((cmd, opt))
            if len(self.acked) == 4 and self.phase == "NEGOTIATE":
                self._begin()
        elif cmd in (WONT, DONT) and opt in (OPT_TTYPE, OPT_EOR, OPT_BINARY):
            if self.phase == "NEGOTIATE":
                self._refuse()
        elif cmd in (WILL, DO) and (cmd, opt) not in self.answered:
            self.answered.add((cmd, opt))     # anything else: no thanks
            self._out(bytes([IAC, DONT if cmd == WILL else WONT, opt]))

    def _subneg(self, data: bytes) -> None:
        if data[:2] == bytes([OPT_TTYPE, TTYPE_IS]) and not self.ttype:
            self.ttype = data[2:].decode("ascii", "replace").strip()
            log.info("%s: terminal type %s", self.name, self.ttype)
            if not self.ttype.upper().startswith("IBM-"):
                return self._refuse()
            self._out(bytes([IAC, DO, OPT_EOR, IAC, WILL, OPT_EOR,
                             IAC, DO, OPT_BINARY, IAC, WILL, OPT_BINARY]))

    def _refuse(self) -> None:
        log.info("%s: not a 3270 emulator (%s); closing", self.name,
                 self.ttype or "no terminal type")
        try:
            self.sock.sendall(NOT_3270)
        except OSError:
            pass
        self.close("not a 3270")

    def _begin(self) -> None:
        """3270 mode.  An extended terminal is asked for a Query Reply
        first; then the logon screen."""
        self.deadline = None
        (rows, cols), extended = model_size(self.ttype)
        self.extended = extended
        self.screen_size, self.alt_screen = (rows, cols), (rows, cols) != (24, 80)
        if extended:
            self.phase = "QUERY"
            self.deadline = self.clock() + QUERY_WAIT
            self._record(query.READ_PARTITION_QUERY)
        else:
            self._uss()

    def _query_reply(self, data: bytes) -> None:
        caps = query.decode(data)
        self.caps = caps
        log.info("%s: 3270 capabilities: %s", self.name, caps.summary())
        if self.ttype.upper() == "IBM-DYNAMIC":
            alt = caps.alternate_size or caps.usable_area
            if alt and alt[0] >= 24 and alt[1] >= 80 \
                    and alt[0] * alt[1] <= 0x3FFF:
                self.screen_size, self.alt_screen = alt, alt != (24, 80)

    # -- the USS logon screen ----------------------------------------------------
    def _uss(self, msg: str = "") -> None:
        self.phase = "USS"
        self.deadline = None
        s = Screen()
        s.text(1, 2, "SNAHOST  -  fake VTAM USS logon", high=True)
        s.text(3, 2, "Terminal %s (%s), %dx%d, from %s" % (
            self.name, self.ttype, *self.screen_size, self.peer))
        s.text(5, 2, "Type  LOGON APPLID(%s)  and press ENTER." %
               self.cfg.applid.upper())
        row = 6
        if self.cfg.term is not None:
            s.text(row, 2, "or    LOGON APPLID(%s) DATA(user@host)" %
                   self.cfg.term_applid)
            row += 1
        if self.cfg.news is not None:
            s.text(row, 2, "or    LOGON APPLID(%s)   for news, weather and "
                   "markets" % self.cfg.news_applid)
            row += 1
        if self.cfg.chat is not None:
            s.text(row, 2, "or    LOGON APPLID(%s)   to chat with the other "
                   "terminals" % self.cfg.chat_applid)
            row += 1
        s.text(row + 1, 2, "LOGOFF disconnects.")
        if msg:
            s.text(row + 3, 2, msg, high=True)
        s.text(20, 1, "===>", high=True)
        s.input(20, 6, 70)
        self.send_3270(s.encode())

    def _uss_input(self, data: bytes) -> None:
        inb = ds3270.parse_inbound(data)
        self.aid_count += 1
        text = inb.text()
        log.info("%s: USS input %s %r", self.name, inb.aid_name, text)
        words = text.upper().replace("(", " ").replace(")", " ").split()
        if not words:
            return self._uss()
        if words[0] in ("LOGOFF", "QUIT", "EXIT"):
            return self.close("logged off")
        if words[0] != "LOGON":
            return self._uss("Unknown command %s" % words[0])
        applid, dest = parse_logon(text, self.cfg.applid)
        if applid not in self.cfg.applications():
            return self._uss("APPLID %s is not available" % applid)
        self.applid, self.logon_data = applid, dest
        self.phase = "DATA"
        log.info("%s: logged on to %s", self.name, applid)
        self.app = self.cfg.make_app(applid, self, dest)
        out = self.app.start()
        if out:
            self.send_3270(out)

    # -- 3270 data --------------------------------------------------------------
    def _on_record(self, data: bytes) -> None:
        if not data:
            return
        if self.phase == "QUERY":
            if data[:1] == bytes([query.AID_SF]):
                self._query_reply(data)
            self._uss()
            return
        if self.phase == "USS":
            if data[:1] == bytes([query.AID_SF]):
                return                     # a late Query Reply
            return self._uss_input(data)
        if self.phase != "DATA" or self.app is None:
            return
        if data[:1] == bytes([query.AID_SF]):
            xfer = getattr(self.app, "xfer", None)
            if xfer is not None and xfer.wants_query_reply:
                xfer.on_query_reply(data)
            elif xfer is not None and getattr(xfer, "wants_sf", False):
                xfer.on_sf(data)
            self._xfer_check()
            return
        inb = ds3270.parse_inbound(data)
        self.aid_count += 1
        if self.mirror is not None and not self.input_hidden:
            for addr, text in inb.fields:
                if addr >= 0:
                    self.mirror.overlay(addr, text)
            self.mirror_version += 1
        if self.input_hidden:
            log.info("%s: %s cursor=%s <%d characters hidden>", self.name,
                     inb.aid_name, inb.cursor, len(inb.text()))
        else:
            log.info("%s: %s cursor=%s %r", self.name, inb.aid_name,
                     inb.cursor, inb.text())
        out, logoff = self.app.handle(inb)
        if out:
            self.send_3270(out)
        if logoff:
            self._end_app()
            self._uss("Logged off %s." % self.applid)

    def _xfer_check(self) -> None:
        x = getattr(self.app, "xfer", None)
        if x is not None and x.finished:
            self.app._xfer_done()

    def _attn(self) -> None:
        if self.phase == "DATA" and hasattr(self.app, "on_signal"):
            log.info("%s: Attn", self.name)
            self.app.on_signal()

    def _end_app(self) -> None:
        app, self.app = self.app, None
        if app is not None and hasattr(app, "close"):
            app.close()

    def tick(self) -> None:
        if self.deadline is not None and self.clock() >= self.deadline:
            if self.phase == "QUERY":
                log.info("%s: no Query Reply; carrying on without", self.name)
                self._uss()
            else:
                self._refuse()
            return
        if self.phase == "DATA" and self.app is not None \
                and hasattr(self.app, "tick"):
            self.app.tick()

    def close(self, why: str = "") -> None:
        if self.phase == "CLOSED":
            return
        self.phase = "CLOSED"
        log.info("%s: TN3270 connection closed (%s)", self.name, why)
        self._end_app()
        self.host.unwatch(self.sock.fileno())
        try:
            self.sock.close()
        except OSError:
            pass
        if self in self.server.sessions:
            self.server.sessions.remove(self)
