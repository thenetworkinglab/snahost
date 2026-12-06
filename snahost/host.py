# SPDX-License-Identifier: GPL-3.0-or-later
"""The fake host: plays VTAM + boundary function for type 2.0 PUs that
reach it over LLC2.

Per PU (one LLC2 link):
    TEST/XID exchange -> SABME/UA -> ACTPU -> ACTLU (each LU)
    -> [USS logon or straight to] BIND -> SDT -> 3270 data

FID2 local addresses used (boundary-function assigned, ODAI=0):
    SSCP <-> PU    DAF'/OAF' = 00/00
    SSCP <-> LU    00 <-> locaddr
    PLU  <-> LU    PLU_ADDR <-> locaddr
"""
from __future__ import annotations

import logging
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from . import ds3270, llc, query, sna
from .app import DemoApp
from .termapp import TermApp, TermConfig
from .sna import PIU, RH, TH

log = logging.getLogger("snahost")
trace = logging.getLogger("snahost.trace")


@dataclass
class Config:
    sap: int = 0x04
    locaddrs: List[int] = field(default_factory=lambda: [2])
    applid: str = "SNAHOST"
    # FID2 local address (and ODAI bit) representing the application (PLU)
    # on LU-LU sessions.  None = probe: try candidates until the PU stops
    # rejecting the BIND with 800F (invalid address combination).
    plu_addr: Optional[int] = None
    plu_odai: bool = False
    plu_swap: bool = False       # put plu_addr in DAF' and the LU in OAF'
    window: int = 2
    sabme: str = "auto"          # auto: send SABME if peer hasn't; wait: never
    sabme_delay: float = 1.0
    xid: str = "xid3"            # reply: xid3 (T2.1), xid3-t4, 4, 2, null
    xid_nodeid: int = 0x05DFFFFE  # higher than CM's 05D00000: we win roles
    cp_name: str = "SNAGATE"
    reactlu: float = 10.0        # re-ACTLU a disabled LU every N s (0 = off)
    reactlu_max: int = 6
    uss: bool = False            # show a USS logon screen instead of auto-BIND
    query: bool = False          # extended-data-stream BIND + Read Partition Query
    query_timeout: float = 5.0
    # 3270 screen size: "24x80"; "auto" = alternate size from the Query
    # Reply (BIND screen size X'03'); or "ROWSxCOLS" as a fixed alternate
    screen: str = "24x80"
    # 3270-to-terminal converter (e.g. ssh) offered as a second application
    term: Optional[TermConfig] = None
    term_applid: str = "SSH"
    # the NEWS application (a newsfeed.NewsService), offered when set
    news: Optional[object] = None
    news_applid: str = "NEWS"
    # the CHAT room (a chatapp.ChatRoom), offered when set
    chat: Optional[object] = None
    chat_applid: str = "CHAT"
    show_screens: bool = False

    def applications(self) -> List[str]:
        apps = [self.applid.upper(), "SNAHOST"]
        if self.term is not None:
            apps.append(self.term_applid.upper())
        if self.news is not None:
            apps.append(self.news_applid.upper())
        if self.chat is not None:
            apps.append(self.chat_applid.upper())
        return list(dict.fromkeys(apps))

    def make_app(self, applid: str, port, data: Optional[str]):
        """The application for applid, talking to its terminal through
        port (an SNA LU session or a TN3270 connection)."""
        if self.term is not None and applid == self.term_applid.upper():
            return TermApp(applid, port, self.term, dest=data)
        if self.news is not None and applid == self.news_applid.upper():
            from .newsapp import NewsApp
            return NewsApp(applid, port, self.news)
        if self.chat is not None and applid == self.chat_applid.upper():
            from .chatapp import ChatApp
            return ChatApp(applid, port, self.chat, data)
        return DemoApp(applid, port.session_info)


def parse_logon(text: str, default: str) -> Tuple[str, Optional[str]]:
    """LOGON APPLID(x) DATA(y) -> ("X", "y"); APPLID defaults to default."""
    m = re.search(r"APPLID\(\s*([^)\s]*)\s*\)", text, re.I)
    d = re.search(r"DATA\(\s*([^)]*?)\s*\)", text, re.I)
    return (m.group(1).upper() if m else default.upper(),
            d.group(1) if d else None)


def parse_screen(s: str) -> Tuple[int, int]:
    """"43x80" -> (43, 80).  ValueError unless it is at least 24x80 and
    small enough for 14-bit addresses."""
    r, _, c = s.lower().partition("x")
    rows, cols = int(r), int(c)
    if rows < 24 or cols < 80 or rows * cols > 0x3FFF or rows > 255 \
            or cols > 255:
        raise ValueError("screen size %s: need at least 24x80, at most "
                         "16383 positions" % s)
    return rows, cols


class LuSession:
    def __init__(self, pu: "PuSession", locaddr: int):
        self.pu, self.locaddr = pu, locaddr
        self.state = "RESET"     # RESET ACTLU_SENT ACTIVE BIND_SENT SDT_SENT DATA
        self.app: Optional[DemoApp] = None
        self.need_bb = True
        self.logged_off = False
        self.chain = bytearray()
        self.slu_cap: Optional[int] = None
        self.reactlu_at: Optional[float] = None
        self.reactlu_count = 0
        cfg = pu.host.cfg
        self.screen_mode = cfg.screen.lower()
        # BIND with extended data stream (and so query): auto needs it
        self.ext_ds = cfg.query or self.screen_mode == "auto"
        self.screen_size: Tuple[int, int] = (24, 80)  # what apps draw on
        self.alt_screen = False             # draw with Erase/Write Alternate
        self.query_at: Optional[float] = None
        self.caps: Optional[query.Capabilities] = None
        self.queried = False
        self.applid = pu.host.cfg.applid    # the application being logged on to
        self.logon_data: Optional[str] = None
        self.direction_ours = False         # HDX flip-flop: may we send?
        # Candidate FID2 headers for host->PU LU-LU traffic: (DAF', OAF', ODAI).
        # The PU answers with DAF'/OAF' mirrored.  Per SNA Formats
        # (GA27-3136-8 p.3-2/3-3) ODAI is reserved except T2.1<->T2.1, the
        # PU is 00, the SSCP 00 and an adjacent T4/5 PU X'FF' - so the PLU
        # is some other "session index" (p.8-91).  Early BIND rejections
        # (800F) were sent while CM's LU still said "SLU disabled".
        cfg, found = pu.host.cfg, pu.host.plu_found
        L = locaddr
        if cfg.plu_addr is not None:
            p = cfg.plu_addr
            tries = [(p, L, cfg.plu_odai) if cfg.plu_swap else (L, p, cfg.plu_odai)]
        else:
            tries = [(L, 0x01, False), (L, L, False)]
            if found is not None:
                tries.insert(0, found)
        self.lulu_tries = list(dict.fromkeys(tries))
        self.lulu_try = 0
        # what the terminal shows, kept only for the operator console
        self.mirror: Optional[ds3270.ScreenBuffer] = (
            ds3270.ScreenBuffer() if pu.host.observed else None)
        self.mirror_version = 0
        self.aid_count = 0          # AID keys pressed: each locks a 3270

    def _mirror(self, stream: bytes, plain: bool = False) -> None:
        m = self.mirror
        if m is None:
            return
        if plain:
            m.show_default()
        m.alt = self.screen_size if self.alt_screen else None
        m.apply(stream)
        self.mirror_version += 1

    @property
    def name(self) -> str:
        return "LU%02X" % self.locaddr

    @property
    def lulu(self) -> Tuple[int, int, bool]:
        return self.lulu_tries[self.lulu_try]

    def matches_lulu(self, th: TH) -> bool:
        """Is this TH (from the PU) LU-LU traffic for our current pair?"""
        daf, oaf, odai = self.lulu
        return (self.state in ("BIND_SENT", "SDT_SENT", "DATA")
                and (th.oaf, th.daf, th.odai) == (daf, oaf, odai))

    def _send_lulu(self, rh: RH, ru: bytes, on_rsp=None) -> None:
        daf, oaf, odai = self.lulu
        self.pu.send_request(daf, oaf, rh, ru, expedited=True, on_rsp=on_rsp,
                             odai=odai)

    def _plu_desc(self) -> str:
        daf, oaf, odai = self.lulu
        return "DAF'=%02X OAF'=%02X ODAI=%d" % (daf, oaf, int(odai))

    # -- SSCP-LU ----------------------------------------------------------
    def activate(self) -> None:
        self.state = "ACTLU_SENT"
        self.pu.send_request(self.locaddr, 0x00, sna.sc_rh(), sna.ACTLU_COLD,
                             expedited=True, on_rsp=self._actlu_rsp)

    def _actlu_rsp(self, rsp: PIU) -> None:
        if rsp.rh.negative:
            log.warning("%s: ACTLU rejected %s", self.name, sna.sense_str(rsp.sense))
            self.state = "RESET"
            return
        self.state = "ACTIVE"
        self.slu_cap = sna.actlu_slu_capability(rsp.ru)
        log.info("%s: SSCP-LU session active; LU says SLU capability %s",
                 self.name, sna.SLU_CAP.get(self.slu_cap, repr(self.slu_cap)))
        if self.slu_cap not in (None, sna.SLU_ENABLED):
            log.info("%s: not sending BIND until the LU NOTIFYs that it is "
                     "enabled - start (or restart) the 3270 session on the "
                     "PS/2", self.name)
            cfg = self.pu.host.cfg
            if cfg.reactlu > 0 and self.reactlu_count < cfg.reactlu_max:
                self.reactlu_at = self.pu.host.clock() + cfg.reactlu
                log.info("%s: will DACTLU + ACTLU again in %gs if still "
                         "disabled (try %d of %d)", self.name, cfg.reactlu,
                         self.reactlu_count + 1, cfg.reactlu_max)
            return
        self._lu_ready()

    def tick(self) -> None:
        if self.query_at is not None and self.pu.host.clock() >= self.query_at:
            log.warning("%s: no Query Reply after %.0f s; carrying on without",
                        self.name, self.pu.host.cfg.query_timeout)
            self._query_done(None)
        if self.app is not None and hasattr(self.app, "tick"):
            self.app.tick()
        if self.reactlu_at is None or self.pu.host.clock() < self.reactlu_at:
            return
        self.reactlu_at = None
        if self.state != "ACTIVE" or self.slu_cap == sna.SLU_ENABLED:
            return
        self.reactlu_count += 1
        log.info("%s: LU still disabled; DACTLU then ACTLU (try %d)",
                 self.name, self.reactlu_count)
        self.state = "RESET"
        self.pu.send_request(self.locaddr, 0x00, sna.sc_rh(), sna.DACTLU,
                             expedited=True,
                             on_rsp=lambda rsp: self.activate())

    def _lu_ready(self) -> None:
        if self.pu.host.cfg.uss:
            self.send_uss_screen()
        else:
            self.bind()

    def send_uss_screen(self, msg: str = "") -> None:
        """USS message on the SSCP-LU session.  OS/2 EE CM shows SSCP-LU
        data as plain characters (3270 orders appear as junk), as VTAM's
        USS messages are: so send EBCDIC text, each line padded to 80
        columns so it lands on its own row."""
        lines = ["",
                 "  SNAHOST  -  fake VTAM USS logon",
                 "",
                 "  Terminal %s on PU %s" % (self.name, self.pu.name),
                 "",
                 "  Type  LOGON APPLID(%s)  and press ENTER." %
                 self.pu.host.cfg.applid]
        cfg = self.pu.host.cfg
        if cfg.term is not None:
            lines.append("  or    LOGON APPLID(%s) DATA(user@host)" %
                         cfg.term_applid)
        if cfg.news is not None:
            lines.append("  or    LOGON APPLID(%s)   for news, weather "
                         "and markets" % cfg.news_applid)
        if cfg.chat is not None:
            lines.append("  or    LOGON APPLID(%s)   to chat with the other "
                         "terminals" % cfg.chat_applid)
        if msg:
            lines += ["", "  " + msg]
        lines.append("")
        text = "".join(line[:80].ljust(80) for line in lines)
        data = text.encode(ds3270.EBCDIC)
        self._mirror(data, plain=True)
        self.pu.send_chain(self.locaddr, 0x00, data)

    def on_sscp_request(self, req: PIU) -> None:
        name = sna.ru_name(req.rh, req.ru)
        if req.rh.wants_response:
            self.pu.send(sna.positive_response(req))
        if name == "NOTIFY":
            cap = sna.notify_slu_capability(req.ru)
            log.info("%s: NOTIFY: SLU capability %s  [%s]", self.name,
                     sna.SLU_CAP.get(cap, repr(cap)), req.ru[3:].hex())
            was = self.slu_cap
            self.slu_cap = cap
            if (cap == sna.SLU_ENABLED and was != sna.SLU_ENABLED
                    and self.state == "ACTIVE"):
                self._lu_ready()
        elif name == "INITSELF":
            log.info("%s: INITSELF (logon request)", self.name)
            if self.state == "ACTIVE":
                self.bind()
        elif name == "data":
            self.aid_count += 1
            inb = ds3270.parse_inbound(req.ru)
            text = inb.text() if inb.aid in ds3270.AID_NAMES else \
                req.ru.decode(ds3270.EBCDIC, "replace").strip()
            log.info("%s: USS input %r", self.name, text)
            self._uss_command(text)

    def applications(self) -> List[str]:
        return self.pu.host.cfg.applications()

    def _uss_command(self, text: str) -> None:
        words = text.upper().replace("(", " ").replace(")", " ").split()
        if not words:
            self.send_uss_screen()
        elif words[0] == "LOGON":
            applid, data = parse_logon(text, self.pu.host.cfg.applid)
            if applid not in self.applications():
                self.send_uss_screen("APPLID %s is not available" % applid)
                return
            self.applid = applid
            self.logon_data = data
            self.bind()
        else:
            self.send_uss_screen("Unknown command %s" % words[0])

    # -- LU-LU ------------------------------------------------------------
    def bind(self) -> None:
        if self.state != "ACTIVE":
            return
        self.state = "BIND_SENT"
        self.need_bb = True
        self.logged_off = False
        daf, oaf, _ = self.lulu
        self.pu.reset_snf(daf, oaf)
        mode = self.screen_mode
        rows, cols = parse_screen(mode) if mode != "auto" else (24, 80)
        auto = mode == "auto" and self.ext_ds
        self.screen_size, self.alt_screen = (rows, cols), (rows, cols) != (24, 80)
        self._send_lulu(sna.sc_rh(),
                        sna.build_bind(self.applid, rows, cols,
                                       ext_ds=self.ext_ds, query_size=auto),
                        on_rsp=self._bind_rsp)

    def _bind_rsp(self, rsp: PIU) -> None:
        if rsp.rh.negative:
            log.warning("%s: BIND (%s) rejected %s", self.name,
                        self._plu_desc(), sna.sense_str(rsp.sense))
            self.state = "ACTIVE"
            if (rsp.sense[0] == 0x80            # path error: wrong addressing
                    and self.lulu_try + 1 < len(self.lulu_tries)):
                self.lulu_try += 1
                log.info("%s: retrying BIND with %s", self.name,
                         self._plu_desc())
                self.bind()
            elif rsp.sense[0] == 0x80:
                log.warning("%s: no address pair left to try", self.name)
            elif self.screen_mode != "24x80":
                log.info("%s: retrying BIND with a 24x80 screen", self.name)
                self.screen_mode = "24x80"
                self.bind()
            elif self.ext_ds:
                log.info("%s: retrying BIND without extended data stream "
                         "(no query)", self.name)
                self.ext_ds = False
                self.bind()
            return
        self.pu.host.plu_found = self.lulu
        log.info("%s: *** BIND accepted with %s *** sending SDT", self.name,
                 self._plu_desc())
        self.state = "SDT_SENT"
        self._send_lulu(sna.sc_rh(), sna.SDT, on_rsp=self._sdt_rsp)

    def _sdt_rsp(self, rsp: PIU) -> None:
        if rsp.rh.negative:
            log.warning("%s: SDT rejected %s", self.name, sna.sense_str(rsp.sense))
            return
        self.state = "DATA"
        self.direction_ours = True
        log.info("%s: session with %s in data traffic state", self.name,
                 self.applid)
        self.app = self._make_app()
        if self.ext_ds:
            self.send_query()
        else:
            self._start_app()

    def _make_app(self):
        return self.pu.host.cfg.make_app(self.applid, self, self.logon_data)

    def _start_app(self) -> None:
        out = self.app.start()
        if out:
            self.send_3270(out)

    def _drop_app(self) -> None:
        app, self.app = self.app, None
        if app is not None and hasattr(app, "close"):
            app.close()

    # -- what TermApp needs from its session (the "port") ---------------------
    @property
    def input_hidden(self) -> bool:
        """Terminal input may be a password (the app says so): keep it out
        of the log."""
        return bool(getattr(self.app, "secret_input", False))

    @property
    def has_direction(self) -> bool:
        return self.state == "DATA" and self.direction_ours

    def clock(self) -> float:
        return self.pu.host.clock()

    def watch(self, fd: int, cb) -> None:
        self.pu.host.watch(fd, cb)

    def unwatch(self, fd: int) -> None:
        self.pu.host.unwatch(fd)

    # -- capability probe ---------------------------------------------------
    def send_query(self) -> None:
        """Read Partition Query, with change-direction so the terminal can
        answer.  The first screen goes out once the Query Reply is in (or
        it is refused, or the timeout passes)."""
        log.info("%s: sending Read Partition Query", self.name)
        self.queried = True
        self.query_at = self.pu.host.clock() + self.pu.host.cfg.query_timeout
        daf, oaf, odai = self.lulu
        self.pu.send_chain(daf, oaf, query.READ_PARTITION_QUERY,
                           bb=self.need_bb, cd=True, odai=odai,
                           on_rsp=self._query_rsp)
        self.need_bb = False
        self.direction_ours = False

    def _query_rsp(self, rsp: PIU) -> None:
        if rsp.rh.negative and self.query_at is not None:
            log.warning("%s: Read Partition Query refused %s", self.name,
                        sna.sense_str(rsp.sense))
            self._query_done(None)

    def _on_query_reply(self, data: bytes) -> None:
        log.info("%s: Query Reply, %d bytes:", self.name, len(data))
        for i in range(0, len(data), 32):
            log.info("    %s", data[i:i + 32].hex())
        caps = query.decode(data)
        for line in caps.lines:
            log.info("  %s", line)
        log.info("%s: 3270 capabilities: %s", self.name, caps.summary())
        self._query_done(caps)

    def _query_done(self, caps: Optional[query.Capabilities]) -> None:
        waiting = self.query_at is not None
        self.query_at = None
        if caps is not None:
            self.caps = caps
            self._pick_screen(caps)
        if waiting and self.state == "DATA" and self.app is not None:
            self.direction_ours = True     # a refused/unanswered query: ours
            self._start_app()

    def _pick_screen(self, caps: query.Capabilities) -> None:
        """--screen auto: the BIND left the alternate size to the terminal;
        use it if it is bigger than 24x80."""
        if self.screen_mode != "auto" or not self.ext_ds:
            return
        alt = caps.alternate_size or caps.usable_area
        if alt and alt[0] >= 24 and alt[1] >= 80 and alt != (24, 80) \
                and alt[0] * alt[1] <= 0x3FFF:
            self.screen_size, self.alt_screen = alt, True
        log.info("%s: screen %dx%d%s", self.name, *self.screen_size,
                 " (alternate, from the Query Reply)" if self.alt_screen
                 else "")

    def session_info(self) -> Dict[str, str]:
        return {"applid": self.applid,
                "locaddr": "%02X" % self.locaddr,
                "pu": self.pu.name,
                "host MAC": llc.mac_str(self.pu.local_mac),
                "peer MAC": llc.mac_str(self.pu.remote_mac),
                "peer SAP": "%02X" % self.pu.rsap,
                "XID": self.pu.peer_xid_desc or "(none)",
                "FID2": self._plu_desc(),
                "screen": "%dx%d" % self.screen_size,
                **({"3270": self.caps.summary() if self.caps else
                    "no Query Reply"} if self.queried else {}),
                "LLC2": "%d frames in, %d out" % (self.pu.link.frames_in,
                                                    self.pu.link.frames_out)}

    @property
    def msg_close_auto(self) -> str:
        """How IND$FILE ends its FT:MSG channel for this terminal: IBM
        PCOMM (a PU 2.0, XID format 0 node type 2) refuses the Close, so
        none; OS/2 1.3 CM (T2.1, XID3) needs it, keeping the direction."""
        return "skip" if self.pu.peer_xid[:1] == b"\x02" else "nocd"

    def on_negative(self, sense: bytes) -> None:
        """A -RSP to LU-LU data we sent (other than 081B)."""
        xfer = getattr(self.app, "xfer", None)
        if xfer is not None and hasattr(xfer, "on_negative"):
            xfer.on_negative(sense)
            self._xfer_check()

    def on_out_of_turn(self) -> None:
        """The terminal refused data sent while it held the direction
        (sense 081B, receiver in transmit mode)."""
        if hasattr(self.app, "on_out_of_turn"):
            self.app.on_out_of_turn()

    def send_3270(self, stream: bytes, cd: bool = True,
                  eb: bool = False, on_done=None) -> None:
        """eb: end the bracket instead of passing the direction (the
        terminal then begins the next one).  on_done: ask for a definite
        response and call on_done(response) when it comes, so the sender
        can wait for the terminal before writing again."""
        if self.pu.host.cfg.show_screens:
            log.info("%s screen out:\n%s", self.name,
                     ds3270.render(stream, *self.screen_size))
        self._mirror(stream)
        daf, oaf, odai = self.lulu
        self.pu.send_chain(daf, oaf, stream, bb=self.need_bb,
                           cd=cd and not eb, eb=eb, odai=odai,
                           on_rsp=on_done, definite=on_done is not None)
        self.need_bb = eb
        if cd or eb:
            self.direction_ours = False

    def on_lulu_request(self, req: PIU) -> None:
        name = sna.ru_name(req.rh, req.ru)
        if req.rh.cat == sna.CAT_SC and name == "UNBIND":
            self.pu.send(sna.positive_response(req))
            log.info("%s: UNBIND from terminal", self.name)
            self.state = "ACTIVE"
            self._drop_app()
            if self.pu.host.cfg.uss:
                self.send_uss_screen("Session ended.")
            return
        if req.rh.cat != sna.CAT_FMD or req.rh.fi:
            if req.rh.wants_response:
                self.pu.send(sna.positive_response(req))
            log.info("%s: %s from terminal", self.name, name)
            if name == "SIGNAL" and hasattr(self.app, "on_signal"):
                self.app.on_signal()
            return
        # 3270 inbound data
        if self.state != "DATA" or self.app is None:
            self.pu.send(sna.negative_response(req, 0x20050000))
            return
        if req.rh.wants_response:
            self.pu.send(sna.positive_response(req))
        if req.rh.bbi:
            self.need_bb = False         # the terminal began the bracket
        if req.rh.ebi:
            self.need_bb = True
        if req.rh.cdi:
            self.direction_ours = True
        if req.rh.bci:
            self.chain = bytearray()
        self.chain += req.ru
        if not req.rh.eci:
            return                       # wait for the rest of the chain
        if self.chain[:1] == bytes([query.AID_SF]):
            xfer = getattr(self.app, "xfer", None)
            if xfer is not None and xfer.wants_query_reply:
                xfer.on_query_reply(bytes(self.chain))     # IND$FILE's
                self._xfer_check()
                return
            if xfer is not None and getattr(xfer, "wants_sf", False):
                xfer.on_sf(bytes(self.chain))              # DFT replies
                self._xfer_check()
                return
            self._on_query_reply(bytes(self.chain))
            return
        inb = ds3270.parse_inbound(bytes(self.chain))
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
            self.unbind()

    def _xfer_check(self) -> None:
        if self.app is not None and self.app.xfer is not None \
                and self.app.xfer.finished:
            self.app._xfer_done()

    def unbind(self) -> None:
        if self.state in ("DATA", "SDT_SENT", "BIND_SENT"):
            log.info("%s: sending UNBIND", self.name)
            self.state, self.logged_off = "ACTIVE", True
            self._drop_app()
            self._send_lulu(sna.sc_rh(), sna.UNBIND_NORMAL,
                            on_rsp=self._unbind_rsp)

    def _unbind_rsp(self, rsp: PIU) -> None:
        if self.pu.host.cfg.uss and self.state == "ACTIVE":
            self.send_uss_screen("Logged off.")

    def deactivate(self) -> None:
        if self.state != "RESET":
            self.unbind()
            self.pu.send_request(self.locaddr, 0x00, sna.sc_rh(), sna.DACTLU,
                                 expedited=True)
            self.state = "RESET"


class PuSession:
    def __init__(self, host: "Host", remote_mac: bytes, rsap: int,
                 local_mac: bytes):
        self.host, self.remote_mac, self.rsap = host, remote_mac, rsap
        self.local_mac = local_mac
        self.name = "PU@" + llc.mac_str(remote_mac)[-8:]
        self.link = llc.LinkStation(local_mac, remote_mac, host.cfg.sap, rsap,
                                    host.send_raw, host.clock,
                                    window=host.cfg.window, name=self.name)
        self.link.on_up = self._link_up
        self.link.on_data = self._on_data
        self.link.on_down = self._link_down
        self.state = "LINK"          # LINK ACTPU_SENT ACTIVE
        self.lus: Dict[int, LuSession] = {}
        self.snf: Dict[Tuple[int, int, bool], int] = {}
        self.pending: Dict[Tuple[int, int, int, bool],
                           Optional[Callable[[PIU], None]]] = {}
        self.reasm = sna.Reassembler()
        self.peer_xid: bytes = b""
        self.peer_xid_desc = ""
        self.sabme_at: Optional[float] = None
        self.ipl_at: Optional[float] = None

    # -- LLC events -------------------------------------------------------
    def _link_up(self) -> None:
        self.sabme_at = None
        log.info("%s: LLC2 up, sending ACTPU", self.name)
        self._activate()

    def _activate(self) -> None:
        self.snf.clear()
        self.pending.clear()
        self.lus = {a: LuSession(self, a) for a in self.host.cfg.locaddrs}
        self.state = "ACTPU_SENT"
        self.send_request(0x00, 0x00, sna.sc_rh(), sna.ACTPU_COLD,
                          expedited=True, on_rsp=self._actpu_rsp)

    IPL_WAIT = 5.0       # go on with ACTPU if DACTPU isn't answered by then

    def reipl(self) -> bool:
        """The operator pressed IPL: end the LU-LU sessions (UNBIND),
        DACTLU each LU and DACTPU the PU, then activate it all again from
        ACTPU.  The LLC2 link stays up.  False if there is no PU to IPL."""
        if not self.link.up or self.state in ("LINK", "IPL"):
            return False
        log.info("%s: IPL from the operator console: UNBIND, DACTLU, DACTPU,"
                 " then ACTPU and ACTLU again", self.name)
        for lu in self.lus.values():
            lu.deactivate()
        self.state = "IPL"
        self.ipl_at = self.host.clock() + self.IPL_WAIT
        self.send_request(0x00, 0x00, sna.sc_rh(), sna.DACTPU, expedited=True,
                          on_rsp=lambda rsp: self._ipl_reactivate())
        return True

    def _ipl_reactivate(self) -> None:
        if self.state != "IPL":
            return
        self.ipl_at = None
        log.info("%s: IPL: sending ACTPU", self.name)
        self._activate()

    def _link_down(self, why: str) -> None:
        log.info("%s: link lost (%s); sessions reset", self.name, why)
        self.state = "LINK"
        for lu in self.lus.values():
            lu._drop_app()
        self.lus = {}
        self.pending.clear()

    def _actpu_rsp(self, rsp: PIU) -> None:
        if rsp.rh.negative:
            log.warning("%s: ACTPU rejected %s", self.name, sna.sense_str(rsp.sense))
            return
        self.state = "ACTIVE"
        log.info("%s: SSCP-PU session active; activating LUs %s", self.name,
                 ",".join("%02X" % a for a in self.lus))
        for lu in self.lus.values():
            lu.activate()

    # -- PIU in/out -------------------------------------------------------
    def reset_snf(self, daf: int, oaf: int) -> None:
        self.snf.pop((daf, oaf, False), None)
        self.snf.pop((daf, oaf, True), None)

    def send(self, piu: PIU) -> None:
        desc = piu.describe()
        trace.info("%s >> %s", self.name, desc)
        self.host.note_piu(self, ">>", desc)
        self.link.send_data(piu.encode())

    def send_request(self, daf: int, oaf: int, rh: RH, ru: bytes,
                     expedited: bool = False,
                     on_rsp: Optional[Callable[[PIU], None]] = None,
                     odai: bool = False) -> None:
        key = (daf, oaf, expedited)
        snf = (self.snf.get(key, 0) + 1) & 0xFFFF
        self.snf[key] = snf
        piu = PIU(TH(daf=daf, oaf=oaf, snf=snf, efi=expedited, odai=odai),
                  rh, ru)
        if on_rsp is not None or rh.wants_response:
            self.pending[(daf, oaf, snf, expedited)] = on_rsp
        self.send(piu)

    def send_chain(self, daf: int, oaf: int, data: bytes, bb: bool = False,
                   cd: bool = False, odai: bool = False, eb: bool = False,
                   on_rsp: Optional[Callable[[PIU], None]] = None,
                   definite: bool = False) -> None:
        """FMD data as an RU chain no element of which exceeds MAX_RU
        (the BIND's RUSIZES 85 = 8 * 2**5 = 256 bytes).  Exception
        response, or with definite a definite response to the chain's
        last RU (the BIND's PRIPROT B1 allows either)."""
        pieces = [data[i:i + self.MAX_RU]
                  for i in range(0, len(data), self.MAX_RU)] or [b""]
        for n, ru in enumerate(pieces):
            first, last = n == 0, n == len(pieces) - 1
            rh = RH(cat=sna.CAT_FMD, dr1=True,
                    eri=not (definite and last), bci=first, eci=last,
                    bbi=bb and first, cdi=cd and last, ebi=eb and last)
            self.send_request(daf, oaf, rh, ru, odai=odai,
                              on_rsp=on_rsp if last else None)

    MAX_RU = 256

    def _secret(self, piu: PIU) -> bool:
        """True for terminal input typed while the program has echo off
        (a password prompt): it must not reach the log."""
        if piu.rh.response:
            return False
        return any(lu.matches_lulu(piu.th) and lu.input_hidden
                   for lu in self.lus.values())

    def _on_data(self, data: bytes) -> None:
        try:
            piu = self.reasm.feed(data)
        except ValueError as e:
            log.warning("%s: unparseable I-frame %s (%s)", self.name,
                        data[:16].hex(), e)
            return
        if piu is None:
            return
        th = piu.th
        desc = piu.describe(redact=self._secret(piu))
        trace.info("%s << %s", self.name, desc)
        self.host.note_piu(self, "<<", desc)
        if piu.rh.response:
            key = (th.oaf, th.daf, th.snf, th.efi)
            cb = self.pending.pop(key, None)
            if piu.rh.negative:
                log.warning("%s: -RSP to %s: %s", self.name,
                            sna.ru_name(piu.rh, piu.ru), sna.sense_str(piu.sense))
                for lu in self.lus.values():
                    if lu.matches_lulu(th):
                        if piu.sense[:2] == b"\x08\x1b":   # wrote out of turn
                            lu.on_out_of_turn()
                        else:
                            lu.on_negative(piu.sense)
            if cb:
                cb(piu)
            return
        for lu in self.lus.values():                    # LU -> PLU
            if lu.matches_lulu(th):
                lu.on_lulu_request(piu)
                return
        if th.daf == 0x00 and th.oaf == 0x00 and not th.odai:   # PU -> SSCP
            if piu.rh.wants_response:
                self.send(sna.positive_response(piu))
            log.info("%s: %s from PU", self.name, sna.ru_name(piu.rh, piu.ru))
            return
        lu = self.lus.get(th.oaf)
        if th.daf == 0x00 and lu is not None and not th.odai:  # LU -> SSCP
            lu.on_sscp_request(piu)
            return
        log.warning("%s: request on unknown address pair %02X->%02X%s",
                    self.name, th.oaf, th.daf, " ODAI" if th.odai else "")
        if piu.rh.wants_response or piu.rh.eri:
            self.send(sna.negative_response(piu, 0x800F0000))

    def tick(self) -> None:
        self.link.tick()
        for lu in list(self.lus.values()):
            lu.tick()
        if self.ipl_at is not None and self.host.clock() >= self.ipl_at:
            log.warning("%s: IPL: no answer to DACTPU; activating anyway",
                        self.name)
            self._ipl_reactivate()
        if (self.sabme_at is not None and self.host.clock() >= self.sabme_at
                and self.link.state == "DISC"):
            self.sabme_at = None
            log.info("%s: peer has not sent SABME; sending ours", self.name)
            self.link.connect()

    def shutdown(self) -> None:
        if self.link.up:
            for lu in self.lus.values():
                lu.deactivate()
            if self.state != "LINK":
                self.send_request(0x00, 0x00, sna.sc_rh(), sna.DACTPU,
                                  expedited=True)


class Host:
    """`macs`: one address, or several the host answers on (e.g. every
    reading of the address typed into Communications Manager).  Each PU
    is served from whichever of them it first sent to."""

    def __init__(self, macs, send_raw: Callable[[bytes], None],
                 clock: Callable[[], float], cfg: Optional[Config] = None,
                 observed: bool = False):
        self.macs: List[bytes] = [macs] if isinstance(macs, bytes) else list(macs)
        self._send_raw, self.clock = send_raw, clock
        # Traffic counts and, with `observed` (the operator console), the
        # recent PIUs and a mirror of each terminal's screen.
        self.observed = observed
        self.frames_in = self.frames_out = 0
        self.bytes_in = self.bytes_out = 0
        self.pius_in = self.pius_out = 0
        self.piu_log: Optional[deque] = deque(maxlen=400) if observed else None
        self.tn = None                  # the TN3270 server, if there is one
        self.cfg = cfg or Config()
        self.pus: Dict[Tuple[bytes, int], PuSession] = {}
        self.last_xid: Dict[Tuple[bytes, int], bytes] = {}
        self.seen_at: Dict[bytes, int] = {}
        self.seen_encap = set()
        self.plu_found: Optional[Tuple[int, bool]] = None
        self.watched: Dict[int, Callable[[], None]] = {}

    def send_raw(self, raw: bytes) -> None:
        self.frames_out += 1
        self.bytes_out += len(raw)
        self._send_raw(raw)

    def note_piu(self, pu: "PuSession", way: str, desc: str) -> None:
        if way == ">>":
            self.pius_out += 1
        else:
            self.pius_in += 1
        if self.piu_log is not None:
            self.piu_log.append((self.clock(), pu.name, way, desc))

    def watch(self, fd: int, cb: Callable[[], None]) -> None:
        """Ask the main loop to call cb when fd is readable."""
        self.watched[fd] = cb

    def unwatch(self, fd: int) -> None:
        self.watched.pop(fd, None)

    def on_fd(self, fd: int) -> None:
        cb = self.watched.get(fd)
        if cb is not None:
            cb()

    @property
    def mac(self) -> bytes:
        return self.macs[0]

    def _local(self, f: llc.Frame) -> bytes:
        return f.dst if f.dst in self.macs else self.mac

    def _pu(self, mac: bytes, sap: int, local: bytes) -> PuSession:
        key = (mac, sap)
        if key not in self.pus:
            self.pus[key] = PuSession(self, mac, sap, local)
            log.info("new partner %s SAP %02X, served as %s",
                     llc.mac_str(mac), sap, llc.mac_str(local))
        return self.pus[key]

    def _reply_u(self, f: llc.Frame, ctrl: int, info: bytes) -> None:
        r = llc.Frame(dst=f.src, src=self._local(f), dsap=f.ssap, ssap=f.dsap,
                      response=True, kind="U", ctrl=ctrl, pf=f.pf, info=info,
                      encap=f.encap, pad=f.pad)
        log.debug(">> %s", r.describe())
        self.send_raw(llc.build(r))

    def on_frame(self, raw: bytes) -> None:
        f = llc.parse(raw)
        if f is None:
            return
        if f.dst not in self.macs and f.dst != llc.BROADCAST:
            return
        if f.dsap not in (0x00, self.cfg.sap):
            return
        self.frames_in += 1
        self.bytes_in += len(raw)
        if f.dst in self.macs and len(self.macs) > 1:
            n = self.seen_at.get(f.dst, 0)
            self.seen_at[f.dst] = n + 1
            if n == 0:
                log.info("*** %s is talking to %s ***", llc.mac_str(f.src),
                         llc.mac_str(f.dst))
        if f.encap != "802.3" and f.src not in self.seen_encap:
            self.seen_encap.add(f.src)
            log.info("%s uses DIX type 80D5 framing (length %s-endian, pad "
                     "byte %02X); replying the same way. Raw: %s",
                     llc.mac_str(f.src),
                     "big" if f.encap == "80d5be" else "little", f.pad,
                     raw[:32].hex())
        if f.kind == "U" and f.ctrl == llc.U_TEST:
            if not f.response:
                log.info("TEST from %s to %s SAP %02X: answering",
                         llc.mac_str(f.src), llc.mac_str(f.dst), f.dsap)
                self._reply_u(f, llc.U_TEST, f.info)
            return
        if f.kind == "U" and f.ctrl == llc.U_XID:
            if not f.response:
                self._on_xid(f)
            return
        if f.dsap != self.cfg.sap or f.dst not in self.macs:
            return
        pu = self.pus.get((f.src, f.ssap))
        if pu is not None and f.dst != pu.local_mac:
            return
        if pu is None:
            if f.kind == "U" and f.ctrl == llc.U_SABME:
                pu = self._pu(f.src, f.ssap, f.dst)
            else:
                if not f.response and f.pf:
                    self._reply_u(f, llc.U_DM, b"")
                return
        pu.link.receive(f)

    def _on_xid(self, f: llc.Frame) -> None:
        desc = sna.describe_xid(f.info)
        # A secondary repeats its XID until the primary sends SABME (PCOMM:
        # every ~54 ms); log a repeat only with -v.
        repeat = self.last_xid.get((f.src, f.ssap)) == f.info
        self.last_xid[(f.src, f.ssap)] = f.info
        (trace.debug if repeat else log.info)(
            "XID from %s SAP %02X: %s  [%s]", llc.mac_str(f.src), f.ssap,
            desc, f.info.hex() or "-")
        if f.dsap == 0x00 or (f.info and f.info[0] == 0x81):
            self._reply_u(f, llc.U_XID, sna.IEEE_XID_CLASS2)
            return
        pu = self._pu(f.src, f.ssap, self._local(f))
        pu.link.encap, pu.link.pad = f.encap, f.pad
        if f.info:
            pu.peer_xid, pu.peer_xid_desc = f.info, desc
        peer3 = sna.parse_xid3(f.info) if f.info else None
        if peer3 and peer3["max_iframes"]:
            # CM (OS/2 1.3 EE) says it can receive only 1 I-frame per ack.
            pu.link.window = max(1, min(self.cfg.window, peer3["max_iframes"]))
        mode = self.cfg.xid
        if mode in ("xid3", "xid3-t4"):
            # OS/2 1.3 EE CM is a T2.1 node: it opens with a null XID and,
            # when answered with a null XID, sends its XID3 and expects an
            # XID3 back (GA27-3136-8 pp.2-4..2-7).
            if not f.info:
                reply = b""
            elif peer3:
                product = [v for k, v in peer3["vectors"] if k == 0x10]
                # Resolve the link-station role.  Real CM: after seeing our
                # higher node ID it switches itself to "secondary" and flags
                # our still-"negotiable" byte 19 bit 2 with CV X'22' 001302.
                if peer3["role"] == 0:              # peer: secondary
                    role = 1
                elif peer3["role"] == 1:            # peer: primary
                    role = 0
                else:
                    role = 1 if self.cfg.xid_nodeid > peer3["nodeid"] else 0
                pu.xid_role = role
                reply = sna.build_xid3(
                    node_type=4 if mode == "xid3-t4" else 2,
                    nodeid=self.cfg.xid_nodeid, cp_name=self.cfg.cp_name,
                    als_name=self.cfg.cp_name[:7] + "1",
                    product_cv=product[0] if product else b"",
                    state=1, role=role, rw=7)
                log.info("answering with our XID3: %s", sna.describe_xid(reply))
            else:
                reply = sna.build_xid0(node_type=4)
        elif mode == "null":
            reply = b""
        else:
            # Format 0 node types (p.2-1): 1=T1, 2=T2, 4=subarea (T4/T5).
            reply = sna.build_xid0(node_type=int(mode))
        self._reply_u(f, llc.U_XID, reply)
        if (peer3 and peer3["role"] == 0 and getattr(pu, "xid_role", None) == 1
                and pu.link.state == "DISC"):
            # Negotiation is complete and we are primary: the primary sends
            # SABME at once.  Real CM re-sends its XID ~10 times, 10 ms apart,
            # then gives up with CV X'22' on our role field.
            log.info("XID3 negotiation complete: we are primary; sending SABME")
            pu.sabme_at = None
            pu.link.connect()
            return
        # In XID3 mode a null XID is only the opening move; wait for its XID3.
        opening = mode in ("xid3", "xid3-t4") and not f.info
        if self.cfg.sabme != "auto" or pu.link.state != "DISC" or opening:
            return
        if f.info[:1] == b"\x02":
            # XID format 0, node type 2: a PU 2.0 (IBM Personal
            # Communications), always the secondary.  It re-sends its XID
            # until the host sends SABME, so send it now.
            log.info("PU 2.0 XID: sending SABME")
            pu.sabme_at = None
            pu.link.connect()
        elif pu.sabme_at is None:      # repeated XIDs must not push it back
            pu.sabme_at = self.clock() + self.cfg.sabme_delay

    def tick(self) -> None:
        for pu in list(self.pus.values()):
            pu.tick()
        if self.tn is not None:
            self.tn.tick()

    def reipl(self) -> int:
        """IPL every attached PU (see PuSession.reipl); how many."""
        n = sum(1 for pu in list(self.pus.values()) if pu.reipl())
        if not n:
            log.info("IPL: no PU is attached")
        return n

    def shutdown(self) -> None:
        for pu in self.pus.values():
            pu.shutdown()

    def close_apps(self) -> None:
        """End every session's application (and so its terminal program).
        Safe to call more than once; used on every way out of snahost."""
        for pu in self.pus.values():
            for lu in pu.lus.values():
                lu._drop_app()
        if self.tn is not None:
            for s in list(self.tn.sessions):
                s._end_app()

    def disconnect_all(self) -> None:
        for pu in self.pus.values():
            pu.link.disconnect()

    @property
    def busy(self) -> bool:
        return any(pu.link.unacked or pu.link.txq for pu in self.pus.values())
