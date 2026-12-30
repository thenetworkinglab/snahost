# SPDX-License-Identifier: GPL-3.0-or-later
"""sudo python3 -m snahost -i en5 [options]"""
from __future__ import annotations

import argparse
import logging
import re
import select
import signal
import sys
import time

from . import __version__, llc
from .host import Config, Host, parse_screen
from .termapp import TermConfig

log = logging.getLogger("snahost")


def _screen_arg(s: str) -> str:
    if s.lower() == "auto":
        return "auto"
    try:
        return "%dx%d" % parse_screen(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            str(e) if "x" in s.lower() else "use auto or ROWSxCOLS, e.g. 43x80")


def resolve_bind(addr: str, run=None) -> str:
    """--tn3270-bind takes an address or an interface name such as en6,
    which becomes that interface's IPv4 address (macOS: ipconfig)."""
    if not re.fullmatch(r"[a-z]+[0-9]+", addr):
        return addr
    import subprocess
    run = run or (lambda argv: subprocess.run(
        argv, capture_output=True, text=True, timeout=5).stdout)
    got = run(["ipconfig", "getifaddr", addr]).strip()
    if not got:
        raise OSError("interface %s has no IPv4 address" % addr)
    return got


def address_hint(cm_address, mac, own_mac: bytes):
    """Lines to warn with when neither --cm-address nor --mac was given.
    Then snahost answers only on the interface's own MAC and the interface
    isn't promiscuous: a PC set up with any other destination address
    (Communications Manager's or PCOMM's usual made-up one) is never even
    seen, and snahost looks dead.  None when an address was given."""
    if cm_address or mac:
        return None
    own = llc.mac_str(own_mac).replace(":", "").upper()
    return ["no --cm-address or --mac: answering only on this interface's "
            "own address, %s" % own,
            "a PC set up with another destination address won't be heard; "
            "give the one typed into Communications Manager or PCOMM, e.g. "
            "--cm-address 4000ECA20080"]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="snahost",
        description="Fake SNA host (VTAM/boundary function) over 802.2 LLC2.")
    p.add_argument("--version", action="version",
                   version="snahost " + __version__)
    p.add_argument("-i", "--interface",
                   help="wired Ethernet interface for SNA over 802.2, e.g. "
                   "en5 (needs root); optional with --tn3270")
    p.add_argument("--mac", help="answer as this MAC (or comma-separated "
                   "MACs) instead of the interface's own; promiscuous mode")
    p.add_argument("--cm-address", metavar="HEX",
                   help="the destination address exactly as typed into "
                   "Communications Manager; the host answers on every way "
                   "CM might convert it and logs which one is used")
    p.add_argument("--sap", default="04", help="local SAP, hex (default 04)")
    p.add_argument("--lu", default="2",
                   help="LU local addresses to activate, e.g. 2 or 2,3,4")
    p.add_argument("--applid", default="SNAHOST",
                   help="primary LU name sent in BIND (default SNAHOST)")
    p.add_argument("--plu-addr", metavar="HEX",
                   help="FID2 address for the application side of LU-LU "
                   "sessions (default: 01, then the LU's own address if "
                   "the BIND is refused with an 80xx path error)")
    p.add_argument("--plu-odai", action="store_true",
                   help="set the ODAI bit on LU-LU traffic (with --plu-addr)")
    p.add_argument("--plu-swap", action="store_true",
                   help="with --plu-addr: send it as DAF' and the LU's "
                   "address as OAF' (instead of the other way round)")
    p.add_argument("--xid", choices=["xid3", "xid3-t4", "4", "2", "null"],
                   default="xid3",
                   help="our reply to the PC's XID: xid3 = negotiate as a "
                   "T2.1 node (default), xid3-t4 = XID3 claiming a subarea "
                   "node, 4/2 = format 0 node type 4/2, null = null XID")
    p.add_argument("--reactlu", type=float, default=10.0, metavar="SECONDS",
                   help="if an LU says it is disabled, DACTLU + ACTLU it "
                   "again after this long, up to 6 times (0 = never)")
    p.add_argument("--window", type=int, default=2,
                   help="LLC2 transmit window (default 2)")
    p.add_argument("--sabme", choices=["auto", "wait"], default="auto",
                   help="auto: bring up the link ourselves after XID if the "
                   "PC doesn't; wait: only answer the PC's SABME")
    p.add_argument("--uss", action="store_true",
                   help="show a USS logon screen; terminal types "
                   "LOGON APPLID(...) instead of being bound at once")
    p.add_argument("--query", action="store_true",
                   help="BIND with extended data stream and send a Read "
                   "Partition Query; logs what the terminal supports "
                   "(colours, highlighting, screen sizes, file transfer)")
    p.add_argument("--screen", default="24x80", type=_screen_arg,
                   metavar="SIZE",
                   help="3270 screen size: 24x80 (default); auto = the "
                   "alternate size the terminal reports (implies --query; "
                   "for PCOMM's 32x80, 43x80, 27x132 ...); or ROWSxCOLS "
                   "as a fixed alternate size")
    g = p.add_argument_group(
        "terminal gateway",
        "offer a second application that runs a terminal program (ssh) on "
        "the 3270: LOGON APPLID(SSH) DATA(user@host)")
    g.add_argument("--ssh", action="store_true",
                   help="enable the gateway application")
    g.add_argument("--ssh-applid", default="SSH", metavar="NAME",
                   help="its application name (default SSH)")
    g.add_argument("--ssh-dest", metavar="USER@HOST",
                   help="always connect here instead of asking")
    g.add_argument("--term-cmd", metavar="COMMAND",
                   help="program to run instead of 'ssh {dest}'; {dest} is "
                   "replaced by the destination (e.g. \"ssh -t {dest} claude\", "
                   "or \"zsh -l\" for a shell on this Mac)")
    g.add_argument("--term-type", default="xterm-256color", metavar="TERM",
                   help="TERM for the program (default xterm-256color)")
    g.add_argument("--term-flow", choices=["lock", "free"], default="lock",
                   help="lock: only write while holding the direction "
                   "(default); free: also write while the keyboard is "
                   "unlocked (OS/2 1.3 CM refuses this with 081B)")
    g.add_argument("--term-ge", choices=["auto", "on", "off"],
                   default="auto",
                   help="draw box lines and blocks with the 3270 APL "
                   "character set (Graphic Escape): auto (default) when "
                   "--query shows the terminal has it")
    g.add_argument("--xfer-delay", type=float, default=None,
                   metavar="SECONDS",
                   help="IND$FILE: wait this long before answering CM's "
                   "command (default 0.2)")
    g.add_argument("--xfer-write", choices=["erase", "write"],
                   default="erase",
                   help="IND$FILE: send each frame as an Erase/Write "
                   "(default) or a plain Write")
    g.add_argument("--xfer-pad", type=int, default=0, metavar="N",
                   help="IND$FILE: pad short frames with nulls to N "
                   "positions (the VM/370 host uses 100)")
    g.add_argument("--xfer-eb", action="store_true",
                   help="IND$FILE: end the SNA bracket after each frame "
                   "instead of only passing the direction")
    g.add_argument("--xfer-mode", choices=["dft", "cut"], default="dft",
                   help="IND$FILE: DFT (structured fields, default; what "
                   "OS/2 1.3 CM uses) or CUT (screens)")
    g.add_argument("--xfer-msg-close", choices=["auto", "nocd", "cd", "skip"],
                   default="auto",
                   help="IND$FILE DFT: how the final message channel ends: "
                   "nocd (Close keeping the direction, which OS/2 1.3 CM "
                   "needs), cd (Close and wait for the PC's answer), skip "
                   "(no Close, which IBM PCOMM needs); auto (default) picks "
                   "skip for a PU 2.0 such as PCOMM, else nocd")
    g.add_argument("--xfer-no-query", action="store_true",
                   help="IND$FILE: skip the Read Partition Query real "
                   "hosts send before the first frame")
    g.add_argument("--term-hold", type=float, default=0.0, metavar="SECONDS",
                   help="give the keyboard back after this long even while "
                   "output is still flowing (default 0 = never)")
    p.add_argument("--news", action="store_true",
                   help="offer the NEWS application: weather, markets and "
                   "headlines, LOGON APPLID(NEWS); settings in "
                   "~/.config/snahost/news.json")
    p.add_argument("--chat", action="store_true",
                   help="offer the CHAT application: one chat room for every "
                   "terminal, LOGON APPLID(CHAT) or LOGON APPLID(CHAT) "
                   "DATA(name); kept in memory only")
    p.add_argument("--news-headlines", action="store_true",
                   help="NEWS without the screen that types out one story at "
                   "a time: just the headlines and the clock")
    p.add_argument("--news-config", metavar="FILE",
                   help="read the NEWS settings from FILE instead")
    p.add_argument("--tn3270", nargs="?", type=int, const=2323,
                   metavar="PORT",
                   help="also serve the applications to TN3270 emulators "
                   "(x3270, c3270, wc3270 ...) on PORT (default 2323); "
                   "needs no root and no -i")
    p.add_argument("--tn3270-bind", default="127.0.0.1", metavar="ADDR",
                   help="address for --tn3270, or an interface name such as "
                   "en6 for its address (default 127.0.0.1, this Mac only; "
                   "0.0.0.0 lets every network in)")
    p.add_argument("--tn3270-channel", action="store_true",
                   help="send channel (non-SNA) 3270 command codes, for "
                   "older emulators such as IBM TCP/IP 2.0 for OS/2's "
                   "tn3270 and PMANT that show a blank screen otherwise")
    p.add_argument("--console", nargs="?", type=int, const=3270,
                   metavar="PORT",
                   help="serve the operator console, a live web page of "
                   "lamps, sessions, the terminal's screen, transfers and "
                   "the trace, at http://127.0.0.1:PORT/ (default 3270)")
    p.add_argument("--console-reveal", action="store_true",
                   help="show full MAC addresses, user@host and IP "
                   "addresses on the console (masked by default)")
    p.add_argument("--sniff", action="store_true",
                   help="log every 802.2 frame on the wire (promiscuous)")
    p.add_argument("--screens", action="store_true",
                   help="print each outbound screen as text")
    p.add_argument("-v", "--verbose", action="count", default=0,
                   help="-v: SNA trace, -vv: also every LLC frame")
    p.add_argument("--log", help="also write the log to this file")
    a = p.parse_args(argv)
    if not a.interface and a.tn3270 is None:
        p.error("give -i INTERFACE (SNA over 802.2), --tn3270, or both")

    handlers = [logging.StreamHandler(sys.stdout)]
    if a.log:
        handlers.append(logging.FileHandler(a.log))
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s.%(msecs)03d %(message)s",
                        datefmt="%H:%M:%S")
    logging.getLogger("snahost.trace").setLevel(
        logging.INFO if a.verbose >= 1 else logging.WARNING)
    logging.getLogger("snahost.llc").setLevel(
        logging.DEBUG if a.verbose >= 2 else logging.INFO)
    if a.verbose >= 2:
        logging.getLogger("snahost").setLevel(logging.DEBUG)

    tr = None
    if a.interface:
        from .bpf import BpfTransport
        try:
            tr = BpfTransport(a.interface,
                              promisc=bool(a.sniff or a.mac or a.cm_address))
        except PermissionError as e:
            print("snahost: %s" % e, file=sys.stderr)
            return 1

    if not tr:
        readings, macs = [], [bytes(6)]
    elif a.cm_address:
        readings = llc.cm_address_readings(llc.parse_mac(a.cm_address))
        macs = [m for _, m in readings]
    elif a.mac:
        readings = []
        macs = [llc.parse_mac(x) for x in a.mac.split(",")]
    else:
        readings, macs = [], [tr.mac]
    cfg = Config(sap=int(a.sap, 16),
                 locaddrs=[int(x, 16) for x in a.lu.split(",")],
                 applid=a.applid, window=a.window, sabme=a.sabme,
                 plu_addr=int(a.plu_addr, 16) if a.plu_addr else None,
                 plu_odai=a.plu_odai, plu_swap=a.plu_swap,
                 xid=a.xid, reactlu=a.reactlu,
                 uss=a.uss, query=a.query, show_screens=a.screens,
                 screen=a.screen)
    if a.ssh or a.term_cmd or a.ssh_dest:
        cfg.term = TermConfig(dest=a.ssh_dest, term=a.term_type,
                              flow=a.term_flow, max_hold=a.term_hold,
                              ge=a.term_ge, xfer_delay=a.xfer_delay,
                              xfer_erase=a.xfer_write == "erase",
                              xfer_pad=a.xfer_pad, xfer_eb=a.xfer_eb,
                              xfer_query=not a.xfer_no_query,
                              xfer_mode=a.xfer_mode,
                              xfer_msg_close=a.xfer_msg_close)
        if a.term_cmd:
            cfg.term.command = TermConfig.parse_command(a.term_cmd)
        cfg.term_applid = a.ssh_applid.upper()
    news = None
    if a.news or a.news_config or a.news_headlines:
        from .newsfeed import NewsService, headlines_only, load_config
        news_cfg = load_config(a.news_config)
        if a.news_headlines:
            headlines_only(news_cfg)
        news = NewsService(news_cfg)
        cfg.news = news
    if a.chat:
        from .chatapp import ChatRoom
        cfg.chat = ChatRoom()
    host = Host(macs, tr.send if tr else (lambda raw: None), time.monotonic,
                cfg, observed=a.console is not None)
    tn = None
    if a.tn3270 is not None:
        from .tn3270 import TnServer
        try:
            tn = TnServer(host, resolve_bind(a.tn3270_bind), a.tn3270,
                          channel=a.tn3270_channel)
        except OSError as e:
            print("snahost: TN3270 on %s port %d: %s" % (
                a.tn3270_bind, a.tn3270, e), file=sys.stderr)
            if tr:
                tr.close()
            return 1
    con = None
    if a.console is not None:
        from .console import Console
        con = Console(host, port=a.console, reveal=a.console_reveal)
        try:
            con.start()
        except OSError as e:
            print("snahost: operator console on port %d: %s" % (a.console, e),
                  file=sys.stderr)
            con.stop()
            if tn:
                tn.close()
            if tr:
                tr.close()
            return 1

    if tr:
        log.info("snahost %s on %s  SAP %02X  LUs %s  APPLID %s", __version__,
                 a.interface, cfg.sap,
                 ",".join("%02X" % x for x in cfg.locaddrs), cfg.applid)
        log.info("screen %s%s", cfg.screen,
                 ", query" if cfg.query or cfg.screen == "auto" else "")
    else:
        log.info("snahost %s, TN3270 only (no -i: no SNA over 802.2)",
                 __version__)
    if tn:
        log.info("TN3270 on %s port %d: connect a 3270 emulator, e.g. "
                 "c3270 %s:%d", tn.bind, tn.port,
                 "127.0.0.1" if tn.bind in ("0.0.0.0", "::") else tn.bind,
                 tn.port)
        if tn.bind not in ("127.0.0.1", "::1", "localhost"):
            log.warning("TN3270 is open to the network on %s, with no "
                        "password: anyone who can reach port %d can use "
                        "the applications%s", tn.bind, tn.port,
                        ", including the SSH gateway with your ssh keys"
                        if cfg.term is not None else "")
    if tr and readings:
        log.info("CM destination address %s; answering on:",
                 a.cm_address.upper())
        for label, m in readings:
            log.info("    %s  (%s)", llc.mac_str(m), label)
    elif tr:
        for m in macs:
            log.info("host MAC %s  (byte-bit-reversed: %s)",
                     llc.mac_str(m).replace(":", "").upper(),
                     llc.mac_str(llc.bitswap_mac(m)).replace(":", "").upper())
    for line in (address_hint(a.cm_address, a.mac, tr.mac) if tr else []) or []:
        log.warning(line)
    if cfg.term is not None:
        log.info("terminal gateway: APPLID %s runs %s", cfg.term_applid,
                 " ".join(cfg.term.argv(cfg.term.dest or "{dest}")))
    if news is not None:
        news.start()
        log.info("NEWS application: weather for %s, %d tickers, %d feeds",
                 news.place, len(news.cfg["tickers"]), len(news.cfg["feeds"]))
    log.info("Remote SAP %02X.  Ctrl-C to stop." % cfg.sap if tr
             else "Ctrl-C to stop.")

    def _stop(signum, frame):
        raise KeyboardInterrupt          # kill / closed terminal: as Ctrl-C
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)

    try:
        while True:
            r, _, _ = select.select(([tr] if tr else []) + list(host.watched),
                                    [], [], 0.05)
            for fd in r:
                if fd is not tr:
                    host.on_fd(fd)
            if tr and tr in r:
                for raw in tr.recv():
                    if a.sniff:
                        _sniff(raw)
                    host.on_frame(raw)
            host.tick()
            if con is not None:
                con.poll()
    except KeyboardInterrupt:
        log.info("shutting down: UNBIND / DACTLU / DACTPU / DISC" if tr
                 else "shutting down")
        host.shutdown()
        end = time.monotonic() + 2.0
        while tr and time.monotonic() < end and host.busy:
            r, _, _ = select.select([tr], [], [], 0.05)
            if r:
                for raw in tr.recv():
                    host.on_frame(raw)
            host.tick()
        host.disconnect_all()
    finally:
        host.close_apps()                # never leave a program running
        if news is not None:
            news.stop()
        if tn is not None:
            tn.close()
        if con is not None:
            con.poll(force=True)
            con.stop()
        if tr:
            tr.close()
    return 0


def _sniff(raw: bytes) -> None:
    is_80d5 = (len(raw) >= 14
               and int.from_bytes(raw[12:14], "big") == llc.DIX_SNA_TYPE)
    f = llc.parse(raw)
    if f is None:
        if is_80d5:
            log.info("sniff: undecodable 80D5 frame: %s", raw[:40].hex())
        return
    if f.dsap in (0x42, 0xAA):                 # skip STP BPDUs, SNAP
        return
    log.info("sniff: %s", f.describe())
    if is_80d5:
        log.info("sniff:   raw %s", raw[:40].hex())


if __name__ == "__main__":
    sys.exit(main())
