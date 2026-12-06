# SPDX-License-Identifier: GPL-3.0-or-later
"""The operator console: a live web page showing what the fake mainframe
is doing.  It has a front panel whose lamps are driven by real traffic, a
mirror of each terminal's 3270 screen, the sessions, IND$FILE progress, the
log and the PIU trace.

    sudo python3 -m snahost -i en5 ... --console
    then open http://127.0.0.1:3270/

The page's one action is IPL (POST /ipl).  It needs a random token that
is put in the page at startup, so no other web page can send it, and a
local Origin; the HTTP thread only queues it and the main loop carries it
out.  The server listens on 127.0.0.1 only, answering only requests that
name it as 127.0.0.1, localhost or [::1] (against DNS rebinding).  The
main loop calls poll(); the HTTP server runs in its own threads and
otherwise only sends what poll() published.

Unless reveal=True, MAC addresses (all but the vendor part), user@host,
IPv4 addresses and home directories are masked in what the page shows.
The screen mirror is not masked: it is what the PS/2 is showing anyway.
"""
from __future__ import annotations

import hmac
import json
import logging
import queue
import re
import secrets
import threading
import time
import weakref
import zlib
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import __version__, llc

log = logging.getLogger("snahost")

DEFAULT_PORT = 3270
STATE_EVERY = 0.1          # seconds between state updates (lamps)
SCREEN_EVERY = 0.1
LOG_KEEP = 300
PIU_KEEP = 150
RING = 400                 # messages kept for clients that fall behind
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")
FONTS = ("3270-Regular.woff",)


# -- masking ----------------------------------------------------------------
_PU_RE = re.compile(r"PU@[0-9a-f]{2}:[0-9a-f]{2}:[0-9a-f]{2}")
_MAC6_RE = re.compile(r"\b([0-9A-Fa-f]{2})([:-])([0-9A-Fa-f]{2})\2([0-9A-Fa-f]{2})"
                      r"\2[0-9A-Fa-f]{2}\2[0-9A-Fa-f]{2}\2[0-9A-Fa-f]{2}\b")
_MAC12_RE = re.compile(r"\b([0-9A-F]{6})[0-9A-F]{6}\b")
_USER_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*")
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_HOME_RE = re.compile(r"/(Users|home)/[^/\s'\"]+")


class Masker:
    """Hides what shouldn't end up in a video: MAC addresses keep only the
    vendor part, PUs become PU1, PU2 ..., user@host, IPv4 addresses and
    home directory names go."""

    def __init__(self, reveal: bool = False):
        self.reveal = reveal
        self.pu_alias: Dict[str, str] = {}

    def pu(self, name: str) -> str:
        if self.reveal:
            return name
        if name not in self.pu_alias:
            self.pu_alias[name] = "PU%d" % (len(self.pu_alias) + 1)
        return self.pu_alias[name]

    def mac(self, mac: bytes) -> str:
        s = llc.mac_str(mac)
        return s if self.reveal else s[:8] + ":··:··:··"

    def text(self, s: str) -> str:
        if self.reveal or not s:
            return s
        s = _PU_RE.sub(lambda m: self.pu(m.group(0)), s)
        s = _MAC6_RE.sub(lambda m: "%s:%s:%s:··:··:··" % (
            m.group(1), m.group(3), m.group(4)), s)
        s = _MAC12_RE.sub(r"\1······", s)
        s = _USER_RE.sub("user@host", s)
        s = _IP_RE.sub(lambda m: m.group(0) if m.group(0) in (
            "127.0.0.1", "0.0.0.0") else "x.x.x.x", s)
        return _HOME_RE.sub(r"/\1/~", s)


def message_id(record: logging.LogRecord) -> str:
    """A console message number in the style of the era, the same every
    run for the same message: SNH + 3 digits + I (info), W or E."""
    n = zlib.crc32(str(record.msg).encode()) % 1000
    level = "E" if record.levelno >= logging.ERROR else \
        "W" if record.levelno >= logging.WARNING else "I"
    return "SNH%03d%s" % (n, level)


class _LogTap(logging.Handler):
    """Collects snahost's log lines (not the PIU trace, which the console
    gets directly) for the page.  Thread-safe: IND$FILE's helpers log
    from their own threads."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.items: deque = deque(maxlen=LOG_KEEP)
        self.items_lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("snahost.trace"):
            return
        try:
            text = record.getMessage()
        except Exception:                          # a bad format string
            text = str(record.msg)
        lines = text.split("\n")
        with self.items_lock:
            self.items.append((record.created, message_id(record),
                               record.levelname[:1], lines[0]))
            for line in lines[1:]:
                self.items.append((record.created, "", "", line))

    def take(self) -> List[tuple]:
        with self.items_lock:
            out = list(self.items)
            self.items.clear()
        return out


# -- the console ---------------------------------------------------------------
def _hms(t: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(t))


def _peer_kind(xid: bytes) -> str:
    if not xid:
        return "no XID yet"
    if xid[0] >> 4 == 3:
        from .sna import parse_xid3
        x = parse_xid3(xid) or {}
        return "T2.1 node (XID3)" + (", CP %s" % x["cp_name"]
                                     if x.get("cp_name") else "")
    if xid[:1] == b"\x02":
        return "PU 2.0 (XID format 0)"
    return "XID %02X" % xid[0]


class Console:
    def __init__(self, host, port: int = DEFAULT_PORT,
                 bind: str = "127.0.0.1", reveal: bool = False,
                 wall=time.time):
        self.host, self.bind, self.port = host, bind, port
        self.mask = Masker(reveal)
        self.wall = wall
        self.started = wall()
        here = Path(__file__).parent
        # The page's only action, IPL, needs this token, which only the
        # page itself has (a web page elsewhere can't read it), and runs
        # on the main loop, never in an HTTP thread.
        self.token = secrets.token_urlsafe(18)
        self.actions: "queue.SimpleQueue[str]" = queue.SimpleQueue()
        self.page = (here / "console.html").read_bytes().replace(
            b"__SNAHOST_TOKEN__", self.token.encode())
        # the 3270 font (BSD-3-Clause, see fonts/LICENSE-3270.txt), served
        # from here so the page needs nothing from the internet
        self.fonts = {name: (here / "fonts" / name).read_bytes()
                      for name in FONTS}
        self.tap = _LogTap()
        logging.getLogger("snahost").addHandler(self.tap)
        # published to the HTTP threads, under self.cond
        self.cond = threading.Condition()
        self.seq = 0
        self.ring: deque = deque(maxlen=RING)
        self.latest_state: Optional[bytes] = None
        self.latest_screens: Dict[str, bytes] = {}
        self.log_tail: deque = deque(maxlen=LOG_KEEP)
        self.piu_tail: deque = deque(maxlen=PIU_KEEP)
        self.stopping = False
        # main-thread bookkeeping
        self._state_at = self._screen_at = -1e9
        self._screen_seen: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
        self._aid_seen: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
        self.locks_total = 0
        self._piu_seen = 0
        self._mips: deque = deque(maxlen=64)
        self._xfers: Dict[str, object] = {}
        self.server: Optional[ThreadingHTTPServer] = None

    # -- main thread -----------------------------------------------------------
    def poll(self, force: bool = False) -> None:
        now = self.wall()
        while True:
            try:
                action = self.actions.get_nowait()
            except queue.Empty:
                break
            if action == "ipl":
                log.info("IPL pressed on the operator console")
                self.host.reipl()
        self._remember_xfers()
        logs = self.tap.take()
        if logs:
            items = [{"time": _hms(t), "id": mid, "lvl": lvl,
                      "text": self.mask.text(text)}
                     for t, mid, lvl, text in logs]
            self._publish({"t": "log", "items": items}, tail=self.log_tail)
        pius = self._new_pius()
        if pius:
            self._publish({"t": "piu", "items": pius}, tail=self.piu_tail)
        if force or now - self._screen_at >= SCREEN_EVERY:
            self._screen_at = now
            for key, lu in self._lus():
                if self._screen_seen.get(lu) != lu.mirror_version \
                        and lu.mirror is not None:
                    self._screen_seen[lu] = lu.mirror_version
                    self._publish(self.screen(key, lu), screen=key)
        if force or now - self._state_at >= STATE_EVERY:
            self._state_at = now
            self._publish(self.state(), state=True)

    def _lus(self) -> List[Tuple[str, object]]:
        out = []
        for pu in list(self.host.pus.values()):
            for lu in list(pu.lus.values()):
                out.append(("%s %s" % (self.mask.pu(pu.name), lu.name), lu))
        for s in self._tn_sessions():
            out.append((s.name, s))
        return out

    def _tn_sessions(self) -> list:
        tn = getattr(self.host, "tn", None)
        return list(tn.sessions) if tn is not None else []

    def _new_pius(self) -> List[dict]:
        plog = self.host.piu_log
        if plog is None:
            return []
        total = self.host.pius_in + self.host.pius_out
        fresh = min(total - self._piu_seen, len(plog))
        self._piu_seen = total
        if fresh <= 0:
            return []
        start = self.wall() - self.host.clock()
        return [{"time": _hms(start + t), "pu": self.mask.pu(pu), "way": way,
                 "desc": self.mask.text(desc)}
                for t, pu, way, desc in list(plog)[-fresh:]]

    def _remember_xfers(self) -> None:
        """Keep each LU's latest transfer, so a finished one stays on the
        page after the gateway has let go of it."""
        for key, lu in self._lus():
            x = getattr(lu.app, "xfer", None)
            if x is not None:
                self._xfers[key] = x

    def _count_locks(self, lu) -> int:
        seen = self._aid_seen.get(lu, 0)
        if lu.aid_count > seen:
            self.locks_total += lu.aid_count - seen
            self._aid_seen[lu] = lu.aid_count
        return lu.aid_count

    def _mips_now(self) -> float:
        """Messages In Per Second: PIUs from the PS/2 over the last 2 s."""
        now = self.host.clock()
        self._mips.append((now, self.host.pius_in))
        while len(self._mips) > 2 and now - self._mips[0][0] > 2.0:
            self._mips.popleft()
        t0, n0 = self._mips[0]
        return round((self.host.pius_in - n0) / (now - t0), 1) \
            if now > t0 else 0.0

    def state(self) -> dict:
        h, m = self.host, self.mask
        plog = h.piu_log
        idle = (h.clock() - plog[-1][0]) if plog else None
        pus = []
        for pu in list(h.pus.values()):
            lus = [self._lu_entry("%s %s" % (m.pu(pu.name), lu.name), lu)
                   for lu in list(pu.lus.values())]
            pus.append({
                "name": m.pu(pu.name), "mac": m.mac(pu.remote_mac),
                "kind": _peer_kind(pu.peer_xid),
                "xid": m.text(pu.peer_xid_desc) or None,
                "link": pu.link.state, "state": pu.state,
                "frames_in": pu.link.frames_in,
                "frames_out": pu.link.frames_out, "lus": lus})
        tns = self._tn_sessions()
        if tns:                    # TN3270 clients, shown as one more "PU"
            pus.append({
                "name": "TN3270", "mac": "TCP port %d" % h.tn.port,
                "kind": "TN3270 " + ", ".join(
                    sorted({s.ttype or "?" for s in tns})),
                "xid": None, "link": "NORMAL", "state": "ACTIVE",
                "frames_in": 0, "frames_out": 0,
                "lus": [self._lu_entry(s.name, s) for s in tns]})
        cfg = h.cfg
        apps = ([cfg.applid.upper()] + ([cfg.term_applid] if cfg.term else [])
                + ([cfg.news_applid] if getattr(cfg, "news", None) else [])
                + ([cfg.chat_applid] if getattr(cfg, "chat", None) else []))
        return {"t": "state", "version": __version__,
                "now": round(self.wall(), 2),
                "uptime": round(self.wall() - self.started),
                "host": {"macs": [m.mac(x) for x in h.macs[:3]],
                         "sap": "%02X" % cfg.sap, "uss": cfg.uss,
                         "screen": cfg.screen, "apps": apps},
                "counters": {"frames_in": h.frames_in,
                             "frames_out": h.frames_out,
                             "bytes_in": h.bytes_in, "bytes_out": h.bytes_out,
                             "pius_in": h.pius_in, "pius_out": h.pius_out},
                "mips": self._mips_now(), "locks": self.locks_total,
                "idle": round(idle, 1) if idle is not None else None,
                "pus": pus}

    def _lu_entry(self, key: str, lu) -> dict:
        """One terminal: an SNA LU session or a TN3270 connection."""
        m, app = self.mask, lu.app
        x = self._xfers.get(key)
        return {
            "key": key, "name": lu.name, "state": lu.state,
            "applid": lu.applid if lu.state in (
                "BIND_SENT", "SDT_SENT", "DATA") else None,
            "dest": m.text(getattr(app, "dest", None) or "") or None,
            "screen": "%dx%d" % lu.screen_size,
            "slu": lu.slu_cap,
            "caps": lu.caps.summary() if lu.caps else None,
            "locked": lu.state in ("BIND_SENT", "SDT_SENT") or (
                lu.state == "DATA" and lu.direction_ours),
            "watch": bool(getattr(app, "watching", False)),
            "aids": self._count_locks(lu),
            "xfer": x.progress() if x is not None else None}

    def screen(self, key: str, lu) -> dict:
        b = lu.mirror
        return {"t": "screen", "key": key, "lu": lu.name,
                "rows": b.rows, "cols": b.cols,
                "cursor": [b.cursor // b.cols, b.cursor % b.cols],
                "cells": b.cells()}

    def _publish(self, msg: dict, state: bool = False,
                 screen: Optional[str] = None,
                 tail: Optional[deque] = None) -> None:
        data = json.dumps(msg, separators=(",", ":")).encode()
        with self.cond:
            self.seq += 1
            self.ring.append((self.seq, data))
            if state:
                self.latest_state = data
            if screen is not None:
                self.latest_screens[screen] = data
            if tail is not None:
                tail.extend(msg["items"])
            self.cond.notify_all()

    # -- HTTP threads --------------------------------------------------------
    def hello(self) -> Tuple[int, List[bytes]]:
        """Everything a newly connected page needs, and the seq it is at.
        Call with self.cond held."""
        out = []
        if self.latest_state:
            out.append(self.latest_state)
        out += self.latest_screens.values()
        if self.log_tail:
            out.append(json.dumps({"t": "log", "items": list(self.log_tail)},
                                  separators=(",", ":")).encode())
        if self.piu_tail:
            out.append(json.dumps({"t": "piu", "items": list(self.piu_tail)},
                                  separators=(",", ":")).encode())
        return self.seq, out

    def start(self) -> None:
        console = self

        class Handler(_Handler):
            pass
        Handler.console = console
        self.server = ThreadingHTTPServer((self.bind, self.port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         kwargs={"poll_interval": 0.5}, daemon=True,
                         name="console-http").start()
        log.info("operator console at http://127.0.0.1:%d/", self.port)

    def stop(self) -> None:
        with self.cond:
            self.stopping = True
            self.cond.notify_all()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        logging.getLogger("snahost").removeHandler(self.tap)

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/" % self.port


class _Handler(BaseHTTPRequestHandler):
    console: Console
    server_version = "snahost-console"

    def log_message(self, fmt, *args):            # keep the log for SNA
        pass

    def _host_ok(self) -> bool:
        h = (self.headers.get("Host") or "").strip().lower()
        if h.startswith("["):
            name = h[:h.find("]") + 1]
        else:
            name = h.split(":")[0]
        return name in LOCAL_HOSTS

    def _plain(self, code: int, text: str) -> None:
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        """POST /ipl: queue an IPL.  Needs the page's token in an
        X-Snahost-Token header (which also forces a browser to ask first
        for any other site), a local Host and, if sent, a local Origin."""
        c = self.console
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(min(n, 4096))
        origin = (self.headers.get("Origin") or "").lower()
        ok_origins = {"http://%s:%d" % (h, c.port)
                      for h in ("127.0.0.1", "localhost", "[::1]")}
        token = self.headers.get("X-Snahost-Token") or ""
        if (not self._host_ok() or (origin and origin not in ok_origins)
                or not hmac.compare_digest(token, c.token)):
            return self._plain(403, "refused\n")
        if self.path.split("?")[0] != "/ipl":
            return self._plain(404, "not found\n")
        c.actions.put("ipl")
        self._plain(202, "IPL queued\n")

    def do_GET(self):
        if not self._host_ok():
            return self._plain(403, "use http://127.0.0.1:%d/\n"
                               % self.console.port)
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            body = self.console.page
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' "
                             "'unsafe-inline'; script-src 'self' "
                             "'unsafe-inline'; img-src 'self' data:")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/events":
            self._events()
        elif path.startswith("/fonts/") and path[7:] in self.console.fonts:
            body = self.console.fonts[path[7:]]
            self.send_response(200)
            self.send_header("Content-Type", "font/woff")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        else:
            self._plain(404, "not found\n")

    def _events(self) -> None:
        c = self.console
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with c.cond:
                seq, msgs = c.hello()
            self._send(b"retry: 1000\n\n", msgs)
            while True:
                with c.cond:
                    c.cond.wait_for(lambda: c.seq > seq or c.stopping,
                                    timeout=15)
                    if c.stopping:
                        return
                    if c.seq == seq:
                        msgs = None
                    elif not c.ring or c.ring[0][0] > seq + 1:
                        seq, msgs = c.hello()     # fell behind: start over
                    else:
                        msgs = [d for s, d in c.ring if s > seq]
                        seq = c.seq
                if msgs is None:
                    self._send(b": ping\n\n", [])
                else:
                    self._send(b"", msgs)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _send(self, head: bytes, msgs: List[bytes]) -> None:
        self.wfile.write(head + b"".join(b"data: " + m + b"\n\n" for m in msgs))
        self.wfile.flush()
