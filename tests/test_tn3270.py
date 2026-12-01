# SPDX-License-Identifier: GPL-3.0-or-later
"""TN3270: a scripted client over a real socket on 127.0.0.1 talks Telnet
to snahost's server: negotiation, the USS screen, logon, data, Attn,
logoff, NEWS without half-duplex, and the operator console.
Run:  python3 -m unittest -v"""
import json
import os
import select
import socket
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from snahost import ds3270, query, tn3270                    # noqa: E402
from snahost.host import Config, Host                        # noqa: E402
from snahost.tn3270 import (DO, DONT, EOR, IAC, IP, OPT_BINARY,  # noqa: E402
                            OPT_EOR, OPT_TTYPE, SB, SE, WILL, WONT)
from test_loopback import SAMPLE_QUERY_REPLY                 # noqa: E402
from test_news import service                                # noqa: E402

USS_INPUT = 20 * 80 + 7


class Client:
    """Just enough of a TN3270 emulator: Telnet in, 3270 records out."""

    def __init__(self, host, port):
        self.host = host
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.sock.setblocking(False)
        self.raw = bytearray()
        self.seen = bytearray()             # everything received
        self.records = []
        self.closed = False
        self.pump()

    def pump(self, seconds=0.08):
        """Run snahost's side (as its main loop does) and read what came."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            fds = list(self.host.watched)
            r = select.select(fds, [], [], 0.01)[0] if fds else []
            for fd in r:
                self.host.on_fd(fd)
            self.host.tick()
            try:
                while True:
                    d = self.sock.recv(65536)
                    if not d:
                        self.closed = True
                        break
                    self.raw += d
                    self.seen += d
            except (BlockingIOError, InterruptedError):
                pass
        self._records()

    def _records(self):
        """Split complete records (ending IAC EOR) off the 3270 data."""
        buf = bytes(self.raw)
        i, cur = 0, bytearray()
        start = 0
        while i < len(buf):
            if buf[i] == IAC and i + 1 < len(buf):
                b = buf[i + 1]
                if b == IAC:
                    cur.append(IAC)
                    i += 2
                    continue
                if b == EOR:
                    self.records.append(bytes(cur))
                    cur = bytearray()
                    i += 2
                    start = i
                    continue
                if b in (WILL, WONT, DO, DONT):
                    i += 3
                    start = i
                    continue
                if b == SB:
                    j = buf.find(bytes([IAC, SE]), i)
                    if j < 0:
                        break
                    i = j + 2
                    start = i
                    continue
                i += 2
                continue
            cur.append(buf[i])
            i += 1
        self.raw = bytearray(buf[start:]) if cur else bytearray()

    def send(self, data):
        self.sock.sendall(data)
        self.pump()

    def record(self, data):
        self.send(data.replace(b"\xff", b"\xff\xff") + bytes([IAC, EOR]))

    def enter(self, text, addr=USS_INPUT, aid=0x7D):
        self.record(bytes([aid]) + ds3270.enc_addr(addr + len(text))
                    + bytes([ds3270.SBA]) + ds3270.enc_addr(addr)
                    + text.encode("cp037"))

    def press(self, aid):
        self.record(bytes([aid]) + ds3270.enc_addr(0))

    def screen(self, rows=24, cols=80, alt=None):
        b = ds3270.ScreenBuffer(rows, cols, alt=alt)
        for r in self.records:
            if r[:1] != bytes([ds3270.CMD_WSF]):
                b.apply(r)
        return b

    def close(self):
        self.sock.close()


class TnTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.host = Host(bytes(6), lambda raw: None, time.monotonic,
                         self.cfg, observed=True)
        self.server = tn3270.TnServer(self.host, "127.0.0.1", 0)
        self.addCleanup(self.server.close)

    def test_negotiation_and_uss(self):
        c = Client(self.host, self.server.port)
        self.addCleanup(c.close)
        self.assertIn(bytes([IAC, DO, OPT_TTYPE]), bytes(c.seen))
        c.sock.sendall(bytes([IAC, WILL, OPT_TTYPE]))
        c.seen.clear()
        c.pump()
        self.assertIn(bytes([IAC, SB, OPT_TTYPE, 1, IAC, SE]), bytes(c.seen))
        c.sock.sendall(bytes([IAC, SB, OPT_TTYPE, 0]) + b"IBM-3278-2"
                       + bytes([IAC, SE]))
        c.seen.clear()
        c.pump()
        for opt in (OPT_EOR, OPT_BINARY):
            self.assertIn(bytes([IAC, DO, opt]), bytes(c.seen))
            self.assertIn(bytes([IAC, WILL, opt]), bytes(c.seen))
        self.assertEqual(c.records, [])            # not in 3270 mode yet
        c.sock.sendall(bytes([IAC, WILL, OPT_EOR, IAC, DO, OPT_EOR,
                              IAC, WILL, OPT_BINARY, IAC, DO, OPT_BINARY,
                              IAC, WILL, 31]))      # NAWS: refused
        c.seen.clear()
        c.pump()
        self.assertIn(bytes([IAC, DONT, 31]), bytes(c.seen))
        text = c.screen().text()
        self.assertIn("LOGON APPLID(SNAHOST)", text)
        self.assertIn("(IBM-3278-2), 24x80", text)

    def logged_on(self, ttype="IBM-3278-2", applid="SNAHOST"):
        c = Client(self.host, self.server.port)
        self.addCleanup(c.close)
        c.sock.sendall(bytes([IAC, WILL, OPT_TTYPE]))
        c.pump()
        c.sock.sendall(bytes([IAC, SB, OPT_TTYPE, 0]) + ttype.encode()
                       + bytes([IAC, SE]))
        c.pump()
        c.sock.sendall(bytes([IAC, WILL, OPT_EOR, IAC, DO, OPT_EOR,
                              IAC, WILL, OPT_BINARY, IAC, DO, OPT_BINARY]))
        c.pump()
        return c

    def test_logon_session_logoff(self):
        c = self.logged_on()
        c.enter("LOGON APPLID(NOSUCH)")
        self.assertIn("APPLID NOSUCH is not available", c.screen().text())
        c.enter("LOGON APPLID(SNAHOST)")
        self.assertIn("fake SNA host", c.screen().text())
        s = self.server.sessions[0]
        self.assertEqual((s.phase, s.applid), ("DATA", "SNAHOST"))
        c.enter("ECHO hello there", addr=20 * 80 + 7)
        self.assertIn("hello there", c.screen().text())
        c.press(0xF3)                              # PF3: log off
        self.assertIn("Logged off SNAHOST.", c.screen().text())
        c.enter("LOGOFF")                          # disconnect
        self.assertTrue(c.closed)
        self.assertEqual(self.server.sessions, [])

    def test_not_a_3270(self):
        c = Client(self.host, self.server.port)
        self.addCleanup(c.close)
        c.sock.sendall(bytes([IAC, WILL, OPT_TTYPE]))
        c.pump()
        c.sock.sendall(bytes([IAC, SB, OPT_TTYPE, 0]) + b"XTERM"
                       + bytes([IAC, SE]))
        c.pump()
        self.assertIn(b"this is a TN3270 server", bytes(c.seen))
        self.assertTrue(c.closed)
        c2 = Client(self.host, self.server.port)  # a plain telnet: WONT
        self.addCleanup(c2.close)
        c2.sock.sendall(bytes([IAC, WONT, OPT_TTYPE]))
        c2.pump()
        self.assertTrue(c2.closed)

    def test_extended_type_is_queried(self):
        c = Client(self.host, self.server.port)
        self.addCleanup(c.close)
        c.sock.sendall(bytes([IAC, WILL, OPT_TTYPE]))
        c.pump()
        c.sock.sendall(bytes([IAC, SB, OPT_TTYPE, 0]) + b"IBM-3278-4-E"
                       + bytes([IAC, SE]))
        c.pump()
        c.sock.sendall(bytes([IAC, WILL, OPT_EOR, IAC, DO, OPT_EOR,
                              IAC, WILL, OPT_BINARY, IAC, DO, OPT_BINARY]))
        c.pump()
        self.assertEqual(c.records[-1], query.READ_PARTITION_QUERY)
        c.record(SAMPLE_QUERY_REPLY)
        s = self.server.sessions[0]
        self.assertTrue(s.caps.graphic_escape)
        self.assertEqual((s.screen_size, s.alt_screen), ((43, 80), True))
        self.assertIn("LOGON APPLID", c.screen().text())

    def test_escape_and_inbound_iac(self):
        self.assertEqual(tn3270.escape(b"\x01\xff\x02"),
                         b"\x01\xff\xff\x02\xff\xef")
        self.assertEqual(tn3270.model_size("IBM-3278-5"), ((27, 132), False))
        self.assertEqual(tn3270.model_size("ibm-3279-3-e"), ((32, 80), True))
        self.assertEqual(tn3270.model_size("IBM-DYNAMIC"), ((24, 80), True))
        c = self.logged_on()
        s = self.server.sessions[0]
        got = []
        s._on_record = got.append
        c.sock.sendall(b"\x7d\xff\xff\x40" + bytes([IAC, EOR]))
        c.pump()
        self.assertEqual(got, [b"\x7d\xff\x40"])

    def test_channel_command_codes(self):
        self.assertEqual(tn3270.channel(b"\xf5\xc3\x11"), b"\x05\xc3\x11")
        self.assertEqual(tn3270.channel(b"\x7e\xc3"), b"\x0d\xc3")
        self.assertEqual(tn3270.channel(b""), b"")
        self.server.close()
        self.server = tn3270.TnServer(self.host, "127.0.0.1", 0, channel=True)
        self.addCleanup(self.server.close)
        c = self.logged_on()
        self.assertEqual(c.records[-1][:1], b"\x05")    # Erase/Write
        self.assertIn("LOGON APPLID", self.server.sessions[0].mirror.text())
        c.enter("LOGON APPLID(SNAHOST)")
        self.assertEqual(c.records[-1][:1], b"\x05")

    def test_basic_terminal_gets_no_set_attribute(self):
        sa = bytes([ds3270.SA, 0x42, 0xF4])
        rec = (b"\xf5\xc3" + bytes([ds3270.SBA]) + ds3270.enc_addr(80) + sa
               + b"\xc1" + bytes([ds3270.RA]) + ds3270.enc_addr(160)
               + bytes([ds3270.GE, 0x85, ds3270.SFE, 1, 0x42, 0x28]))
        self.assertEqual(tn3270.basic(rec), rec.replace(sa, b""))
        self.assertEqual(tn3270.basic(query.READ_PARTITION_QUERY),
                         query.READ_PARTITION_QUERY)
        self.cfg.news = service()
        c = self.logged_on("IBM-3278-2")
        c.enter("LOGON APPLID(NEWS)")
        self.assertIn("HEADLINES", c.screen().text())
        for r in c.records:
            self.assertEqual(tn3270.basic(r), r)       # no SA left
        c2 = self.logged_on("IBM-3278-2-E")
        c2.record(SAMPLE_QUERY_REPLY)
        c2.enter("LOGON APPLID(NEWS)")
        self.assertTrue(any(tn3270.basic(r) != r for r in c2.records))

    def test_attn_is_interrupt_process(self):
        c = self.logged_on()
        c.enter("LOGON APPLID(SNAHOST)")
        s = self.server.sessions[0]
        signals = []
        s.app.on_signal = lambda: signals.append(1)
        c.sock.sendall(bytes([IAC, IP]))
        c.pump()
        self.assertEqual(signals, [1])

    def test_news_stays_live_and_keeps_the_keyboard(self):
        self.cfg.news = service()
        c = self.logged_on()
        c.enter("LOGON APPLID(NEWS)")
        self.assertIn("HEADLINES", c.screen().text())
        app = self.server.sessions[0].app
        self.assertTrue(app.duplex)
        self.assertNotIn("LIVE:", c.screen().text())     # keys shown instead
        self.assertIn("PF5=Refresh", c.screen().text())
        self.assertNotIn("PF13", c.screen().text())      # always live here
        t = [9000.0]
        app.wall = lambda: t[0]
        n = len(c.records)
        t[0] += 1
        c.pump(0.4)                                # a frame is 0.25 s
        live = c.records[n:]
        self.assertTrue(live)                      # the clock, unasked
        wcc = live[-1][1]
        self.assertTrue(wcc & 0x02)                # keyboard restored
        self.assertFalse(wcc & 0x01)               # typing kept (no MDT reset)
        c.enter("2", addr=23 * 80 + 6)             # no Attn needed
        self.assertIn("STORY 2 OF", c.screen().text())
        self.assertTrue(app.live)

    def test_console_shows_tn_sessions(self):
        from snahost.console import Console
        con = Console(self.host, port=0)
        self.addCleanup(con.stop)
        c = self.logged_on("IBM-3278-2")
        c.enter("LOGON APPLID(SNAHOST)")
        con.poll(force=True)
        st = json.loads(con.latest_state)
        tn = [p for p in st["pus"] if p["name"] == "TN3270"][0]
        self.assertEqual(tn["kind"], "TN3270 IBM-3278-2")
        self.assertEqual((tn["lus"][0]["name"], tn["lus"][0]["state"],
                          tn["lus"][0]["applid"]), ("TN1", "DATA", "SNAHOST"))
        self.assertIn("fake SNA host", "".join(
            t for row in json.loads(con.latest_screens["TN1"])["cells"]
            for t, _, _ in row))


if __name__ == "__main__":
    unittest.main()
