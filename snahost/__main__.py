# SPDX-License-Identifier: GPL-3.0-or-later
"""sudo python3 -m snahost -i en5 [options]"""
from __future__ import annotations

import argparse
import logging
import select
import sys
import time

from . import __version__, llc
from .host import Config, Host

log = logging.getLogger("snahost")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="snahost",
        description="Fake SNA host (VTAM/boundary function) over 802.2 LLC2.")
    p.add_argument("--version", action="version",
                   version="snahost " + __version__)
    p.add_argument("-i", "--interface", required=True,
                   help="wired Ethernet interface, e.g. en5")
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
    p.add_argument("--sniff", action="store_true",
                   help="log every 802.2 frame on the wire (promiscuous)")
    p.add_argument("--screens", action="store_true",
                   help="print each outbound screen as text")
    p.add_argument("-v", "--verbose", action="count", default=0,
                   help="-v: SNA trace, -vv: also every LLC frame")
    p.add_argument("--log", help="also write the log to this file")
    a = p.parse_args(argv)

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

    from .bpf import BpfTransport
    try:
        tr = BpfTransport(a.interface,
                          promisc=bool(a.sniff or a.mac or a.cm_address))
    except PermissionError as e:
        print("snahost: %s" % e, file=sys.stderr)
        return 1

    if a.cm_address:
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
                 uss=a.uss, query=a.query, show_screens=a.screens)
    host = Host(macs, tr.send, time.monotonic, cfg)

    log.info("snahost %s on %s  SAP %02X  LUs %s  APPLID %s", __version__,
             a.interface,
             cfg.sap, ",".join("%02X" % x for x in cfg.locaddrs), cfg.applid)
    if readings:
        log.info("CM destination address %s; answering on:",
                 a.cm_address.upper())
        for label, m in readings:
            log.info("    %s  (%s)", llc.mac_str(m), label)
    else:
        for m in macs:
            log.info("host MAC %s  (byte-bit-reversed: %s)",
                     llc.mac_str(m).replace(":", "").upper(),
                     llc.mac_str(llc.bitswap_mac(m)).replace(":", "").upper())
    log.info("Remote SAP %02X.  Ctrl-C to stop.", cfg.sap)

    try:
        while True:
            r, _, _ = select.select([tr], [], [], 0.05)
            if r:
                for raw in tr.recv():
                    if a.sniff:
                        _sniff(raw)
                    host.on_frame(raw)
            host.tick()
    except KeyboardInterrupt:
        log.info("shutting down: UNBIND / DACTLU / DACTPU / DISC")
        host.shutdown()
        end = time.monotonic() + 2.0
        while time.monotonic() < end and host.busy:
            r, _, _ = select.select([tr], [], [], 0.05)
            if r:
                for raw in tr.recv():
                    host.on_frame(raw)
            host.tick()
        host.disconnect_all()
    finally:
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
