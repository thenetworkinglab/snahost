# SPDX-License-Identifier: GPL-3.0-or-later
"""The operator console: masking, the screen mirror, the published state
and the HTTP server.  Run:  python3 -m unittest -v"""
import http.client
import json
import logging
import os
import re
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from snahost import ds3270, indfile                         # noqa: E402
from snahost.console import Console, Masker, message_id     # noqa: E402
from snahost.host import Config, Host                       # noqa: E402
from test_loopback import HOST_MAC, Rig                     # noqa: E402


def info_logging(test):
    """snahost runs with INFO logging (basicConfig); unittest leaves the
    logger at WARNING, so the console would see no INFO lines."""
    lg = logging.getLogger("snahost")
    old = lg.level
    lg.setLevel(logging.INFO)
    test.addCleanup(lg.setLevel, old)


def observed_rig(cfg=None):
    rig = Rig(cfg)
    rig.host = Host(HOST_MAC, rig.to_pc.append, lambda: rig.now[0],
                    cfg or Config(), observed=True)
    return rig


def screen_text(msg):
    return "\n".join("".join(t for t, _, _ in row) for row in msg["cells"])


class MaskTests(unittest.TestCase):
    def test_masks_what_should_not_be_filmed(self):
        m = Masker()
        s = m.text("PU@00:00:70: new partner 00:00:c0:12:34:56 at "
                   "4000ECA20080 for operator@studio.local 10.1.2.3 "
                   "/Users/someone/.ssh/x")
        self.assertNotIn("12:34:56", s)
        self.assertIn("00:00:c0:··:··:··", s)
        self.assertIn("4000EC······", s)
        self.assertIn("PU1:", s)
        self.assertIn("user@host", s)
        self.assertNotIn("studio", s)
        self.assertIn("x.x.x.x", s)
        self.assertEqual(m.text("console at http://127.0.0.1:3270/"),
                         "console at http://127.0.0.1:3270/")
        self.assertIn("/Users/~/.ssh/x", s)
        self.assertEqual(m.pu("PU@00:00:70"), "PU1")
        self.assertEqual(m.pu("PU@11:22:33"), "PU2")
        self.assertEqual(m.mac(bytes.fromhex("0000c07d0928")),
                         "00:00:c0:··:··:··")

    def test_reveal_and_hex_dumps(self):
        self.assertEqual(Masker(reveal=True).text("a@b 00:11:22:33:44:55"),
                         "a@b 00:11:22:33:44:55")
        dump = "    88000e81808081858687889 5a6"
        self.assertEqual(Masker().text(dump), dump)   # lower case hex stays

    def test_message_ids_are_stable(self):
        r = logging.LogRecord("snahost", logging.INFO, "", 0,
                              "%s: LLC2 up, sending ACTPU", ("PU@x",), None)
        w = logging.LogRecord("snahost", logging.WARNING, "", 0,
                              "%s: LLC2 up, sending ACTPU", ("PU@y",), None)
        self.assertRegex(message_id(r), r"^SNH\d{3}I$")
        self.assertEqual(message_id(r)[:6], message_id(w)[:6])
        self.assertTrue(message_id(w).endswith("W"))


class MirrorTests(unittest.TestCase):
    def test_base_colours_and_hidden_fields(self):
        s = ds3270.Screen()
        s.text(0, 0, "PROT")
        s.text(1, 0, "BRIGHT", high=True)
        s.input(2, 0, 10)
        s.input(3, 0, 10, hidden=True)
        stream = s.encode()
        # data typed into the fields arrives from the PC: put some there
        b = ds3270.ScreenBuffer().apply(stream)
        b.overlay(2 * 80 + 1, "typed")
        b.overlay(3 * 80 + 1, "secret")
        rows = b.cells()

        def style_of(row, text):
            for t, c, f in rows[row]:
                if text in t:
                    return c, f
            self.fail("%r not on row %d: %r" % (text, row, rows[row]))
        self.assertEqual(style_of(0, "PROT"), (1, ""))       # blue
        self.assertEqual(style_of(1, "BRIGHT"), (7, "h"))    # white
        self.assertEqual(style_of(2, "typed"), (4, ""))      # green
        self.assertNotIn("secret", "".join(t for t, _, _ in rows[3]))
        self.assertEqual(len(rows), 24)
        self.assertTrue(all(sum(len(t) for t, _, _ in r) == 80 for r in rows))

    def test_extended_colour_and_reverse(self):
        b = ds3270.ScreenBuffer().apply(bytes(
            [ds3270.CMD_ERASE_WRITE, 0xC3, ds3270.SBA]) + ds3270.enc_addr(0)
            + bytes([ds3270.SFE, 2, 0xC0, 0x60, 0x42, 0xF6])
            + "HI".encode("cp037")
            + bytes([ds3270.SA, 0x41, 0xF2]) + "REV".encode("cp037"))
        row = b.cells()[0]
        self.assertIn((" HI", 6, ""), row)       # yellow field (and its attribute)
        self.assertIn(("REV", 6, "r"), [(t[:3], c, f) for t, c, f in row])

    def test_unformatted_text_is_green(self):
        b = ds3270.ScreenBuffer()
        b.apply("  SNAHOST".encode("cp037"))
        self.assertEqual(b.cells()[0][0][1], 4)


class ConsoleStateTests(unittest.TestCase):
    def setUp(self):
        info_logging(self)
        self.rig = observed_rig()
        self.con = Console(self.rig.host, port=0,
                           wall=lambda: 1000.0 + self.rig.now[0])
        self.addCleanup(self.con.stop)

    def state(self):
        self.con.poll(force=True)
        return json.loads(self.con.latest_state)

    def test_a_session_seen_through_the_console(self):
        st = self.state()
        self.assertEqual(st["pus"], [])
        self.rig.bring_up()
        st = self.state()
        pu = st["pus"][0]
        self.assertEqual(pu["name"], "PU1")
        self.assertEqual(pu["mac"], "02:00:00:··:··:··")
        self.assertEqual(pu["kind"], "PU 2.0 (XID format 0)")
        lu = pu["lus"][0]
        self.assertEqual((lu["name"], lu["state"], lu["applid"]),
                         ("LU02", "DATA", "SNAHOST"))
        self.assertGreater(st["counters"]["pius_in"], 0)
        self.assertGreater(st["counters"]["frames_out"], 0)
        scr = json.loads(self.con.latest_screens["PU1 LU02"])
        self.assertEqual((scr["rows"], scr["cols"]), (24, 80))
        self.assertIn("fake SNA host", screen_text(scr))
        self.assertEqual(st["locks"], 0)

        self.rig.pc.type_enter("ECHO hello")
        self.rig.pump()
        st = self.state()
        self.assertEqual(st["locks"], 1)
        self.assertIn("hello", screen_text(
            json.loads(self.con.latest_screens["PU1 LU02"])))

    def test_logs_and_trace_are_published_masked(self):
        self.rig.bring_up()
        self.con.poll(force=True)
        logs = list(self.con.log_tail)
        self.assertTrue(logs)
        self.assertTrue(all(re.match(r"^(SNH\d{3}[IWE])?$", i["id"])
                            for i in logs))
        everything = json.dumps(logs) + json.dumps(list(self.con.piu_tail))
        self.assertNotIn("00:00:70", everything)             # the PC's MAC
        self.assertIn("PU1", everything)
        self.assertTrue(any("ACTPU" in p["desc"] for p in self.con.piu_tail))
        self.assertEqual({p["way"] for p in self.con.piu_tail}, {">>", "<<"})

    def test_lock_count_survives_the_link_going_down(self):
        self.rig.bring_up()
        self.rig.pc.type_enter("TIME")
        self.rig.pump()
        self.assertEqual(self.state()["locks"], 1)
        pu = next(iter(self.rig.host.pus.values()))
        old = pu.lus[2]
        pu._link_down("test")            # the LU sessions are thrown away
        pu._link_up()                    # and made again: ACTPU ... BIND
        self.rig.pump()
        self.rig.advance(1.0)
        self.assertIsNot(pu.lus[2], old)
        self.assertEqual(pu.lus[2].state, "DATA")
        self.rig.pc.type_enter("TIME")
        self.rig.pump()
        self.assertEqual(self.state()["locks"], 2)

    def test_unobserved_host_keeps_no_mirror(self):
        rig = Rig()
        rig.bring_up()
        lu = next(iter(rig.host.pus.values())).lus[2]
        self.assertIsNone(lu.mirror)
        self.assertIsNone(rig.host.piu_log)
        self.assertGreater(rig.host.pius_in, 0)


class ProgressTests(unittest.TestCase):
    def test_dft_get_progress(self):
        cmd = indfile.parse_command("IND$FILE GET 'APP.EXE' BINARY")
        x = indfile.DftTransfer(cmd, None, lambda *a: None, "LU02",
                                runner=lambda argv: (0, b"x" * 3000, b""),
                                clock=lambda: 5.0, start_delay=0, query=False)
        for _ in range(200):
            if x.fetch.done:
                break
            time.sleep(0.01)
        x.tick()
        p = x.progress()
        self.assertEqual((p["direction"], p["name"], p["mode"], p["done"],
                          p["total"]), ("GET", "APP.EXE", "binary", 0, 3000))
        x.next = 1
        self.assertEqual(x.progress()["done"], len(x.records[0]))

    def test_dft_put_total_unknown_until_eof(self):
        cmd = indfile.parse_command("IND$FILE PUT 'NOTES.TXT' ASCII CRLF")
        x = indfile.DftTransfer(cmd, None, lambda *a: None, "LU02",
                                clock=lambda: 0.0, start_delay=0, query=False)
        x.tick()
        x.size = 512
        p = x.progress()
        self.assertEqual((p["direction"], p["done"], p["total"], p["mode"]),
                         ("PUT", 512, None, "ascii"))


class ServerTests(unittest.TestCase):
    def setUp(self):
        info_logging(self)
        self.rig = observed_rig()
        self.con = Console(self.rig.host, port=0)
        self.con.start()
        self.addCleanup(self.con.stop)
        self.rig.bring_up()
        self.con.poll(force=True)

    def request(self, path, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.con.port, timeout=5)
        c.putrequest("GET", path, skip_host=True)
        c.putheader("Host", host or "127.0.0.1:%d" % self.con.port)
        c.endheaders()
        return c, c.getresponse()

    def test_page(self):
        c, r = self.request("/")
        body = r.read()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertIn(b"<canvas id=\"model\" aria-label=\"MAC\">", body)
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        c, r = self.request("/nothing")
        r.read()
        c.close()
        self.assertEqual(r.status, 404)

    def post(self, path, token=None, origin=None):
        c = http.client.HTTPConnection("127.0.0.1", self.con.port, timeout=5)
        headers = {"Content-Length": "0"}
        if token is not None:
            headers["X-Snahost-Token"] = token
        if origin is not None:
            headers["Origin"] = origin
        c.request("POST", path, headers=headers)
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    def test_ipl_needs_the_token_and_a_local_origin(self):
        self.assertIn(self.con.token.encode(), self.request("/")[1].read())
        self.assertEqual(self.post("/ipl"), 403)
        self.assertEqual(self.post("/ipl", token="wrong"), 403)
        self.assertEqual(self.post("/ipl", token=self.con.token,
                                   origin="http://evil.example"), 403)
        self.assertEqual(self.post("/nothing", token=self.con.token), 404)
        self.con.poll(force=True)
        self.assertNotIn("DACTPU", self.rig.pc.requests)     # nothing queued
        here = "http://127.0.0.1:%d" % self.con.port
        self.assertEqual(self.post("/ipl", token=self.con.token, origin=here),
                         202)
        self.con.poll(force=True)                  # the main loop runs it
        self.rig.pump()
        self.rig.advance(1.0)
        self.assertIn("DACTPU", self.rig.pc.requests)
        after = self.rig.pc.requests[self.rig.pc.requests.index("DACTPU"):]
        self.assertEqual(after[:3], ["DACTPU", "ACTPU", "ACTLU"])
        lu = next(iter(self.rig.host.pus.values())).lus[2]
        self.assertEqual(lu.state, "DATA")

    def test_fonts_and_nothing_else(self):
        c, r = self.request("/fonts/3270-Regular.woff")
        body = r.read()
        c.close()
        self.assertEqual((r.status, r.getheader("Content-Type"), body[:4]),
                         (200, "font/woff", b"wOFF"))
        for path in ("/fonts/../console.py", "/fonts/LICENSE-3270.txt",
                     "/fonts/", "/console.py"):
            c, r = self.request(path)
            r.read()
            c.close()
            self.assertEqual(r.status, 404, path)

    def test_other_host_names_are_refused(self):
        c, r = self.request("/events", host="evil.example:3270")
        r.read()
        c.close()
        self.assertEqual(r.status, 403)
        c, r = self.request("/", host="localhost:%d" % self.con.port)
        r.read()
        c.close()
        self.assertEqual(r.status, 200)

    def test_event_stream(self):
        c, r = self.request("/events")
        self.assertEqual(r.getheader("Content-Type"), "text/event-stream")
        kinds = set()
        while not {"state", "screen", "log", "piu"} <= kinds:
            line = r.fp.readline()
            self.assertTrue(line, "stream ended")
            if line.startswith(b"data: "):
                kinds.add(json.loads(line[6:])["t"])
        # and a live update after the hello
        self.rig.pc.type_enter("TIME")
        self.rig.pump()
        self.con.poll(force=True)
        while True:
            line = r.fp.readline()
            if line.startswith(b"data: ") and json.loads(line[6:])["t"] == "state":
                self.assertEqual(json.loads(line[6:])["locks"], 1)
                break
        c.close()


if __name__ == "__main__":
    unittest.main()
