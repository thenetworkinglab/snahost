# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the 3270-to-terminal gateway: the VT emulator, the colour and
character mapping, and whole sessions through the simulated PS/2."""
import os
import select
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from snahost import ds3270, sna, termapp, vt                # noqa: E402
from snahost.host import Config                             # noqa: E402
from snahost.sna import PIU, RH, TH                         # noqa: E402
from snahost.termapp import TermConfig                      # noqa: E402
from test_loopback import (CM_QUERY_REPLY, SAMPLE_QUERY_REPLY,  # noqa: E402
                           Rig, _qr)

INPUT = termapp.INPUT


class FakeProc:
    """Stands in for ssh: the test pushes output with app.on_output()."""

    def __init__(self, argv, rows, cols, term):
        self.argv, self.size, self.term = argv, (rows, cols), term
        self.written = []
        self.hide = False
        self.closed = False

    def write(self, data):
        self.written.append(data)

    def flush(self):
        pass

    def echo_off(self):
        return self.hide

    def poll(self):
        return 0 if self.closed else None

    def close(self):
        self.closed = True


class VtTests(unittest.TestCase):
    def test_text_and_cursor(self):
        t = vt.Terminal(5, 20)
        t.feed(b"hello\r\nworld\x1b[1;3HX\x1b[6n")
        self.assertEqual(t.text(), "heXlo\nworld")
        self.assertEqual(bytes(t.replies), b"\x1b[1;4R")

    def test_sgr_colours(self):
        t = vt.Terminal(3, 20)
        t.feed(b"\x1b[1;31mA\x1b[38;5;244mB\x1b[38;2;215;119;87mC"
               b"\x1b[48:5:2mD\x1b[0;7mE\x1b[m")
        cells = [a for _, a in t.buf[0][:5]]
        self.assertEqual((cells[0].fg, cells[0].bold), (1, True))
        self.assertEqual(cells[1].fg, 244)
        self.assertEqual(cells[2].fg, (215, 119, 87))
        self.assertEqual(cells[3].bg, 2)
        self.assertTrue(cells[4].reverse)
        self.assertEqual(t.attr, vt.DEFAULT)

    def test_erase_and_insert_delete(self):
        t = vt.Terminal(4, 10)
        t.feed(b"abcdefghij\r\n1234567890\x1b[1;4H\x1b[2P\x1b[2;3H\x1b[K")
        self.assertEqual(t.text(), "abcfghij\n12")
        t.feed(b"\x1b[1;1H\x1b[L")
        self.assertEqual(t.text(), "\nabcfghij\n12")
        t.feed(b"\x1b[2J")
        self.assertEqual(t.text(), "")

    def test_autowrap_and_scroll(self):
        t = vt.Terminal(3, 5)
        t.feed(b"12345")                       # cursor waits at the margin
        self.assertEqual((t.y, t.x, t.wrap_pending), (0, 4, True))
        t.feed(b"6\r\nab\r\ncd")
        self.assertEqual(t.text(), "6\nab\ncd")       # scrolled one line

    def test_scroll_region(self):
        t = vt.Terminal(4, 5)
        t.feed(b"top\x1b[2;3r\x1b[2;1Ha\r\nb\r\nc\x1b[r\x1b[4;1Hend")
        self.assertEqual(t.text(), "top\nb\nc\nend")

    def test_alt_screen_restores(self):
        t = vt.Terminal(3, 10)
        t.feed(b"shell$\x1b[?1049h\x1b[2J\x1b[Hfull\x1b[?1049l")
        self.assertEqual(t.text(), "shell$")
        self.assertEqual((t.y, t.x), (0, 6))

    def test_wide_and_dec_graphics(self):
        t = vt.Terminal(2, 10)
        t.feed("日x".encode() + b"\x1b(0lqk\x1b(B")
        self.assertEqual(t.buf[0][0][0], "日")
        self.assertEqual(t.buf[0][1][0], "")
        self.assertEqual(t.text(), "日x┌─┐")

    def test_osc_title_and_split_utf8(self):
        t = vt.Terminal(2, 10)
        t.feed(b"\x1b]0;my title\x07ok \xe2\x9c")
        t.feed(b"\xbb")                        # ✻ split across two reads
        self.assertEqual(t.title, "my title")
        self.assertEqual(t.text(), "ok ✻")

    def test_modes(self):
        t = vt.Terminal(2, 10)
        t.feed(b"\x1b[?1h\x1b[?2004h\x1b[?2026$p")
        self.assertTrue(t.app_cursor)
        self.assertTrue(t.bracketed_paste)
        self.assertEqual(bytes(t.replies), b"\x1b[?2026;0$y")


class MappingTests(unittest.TestCase):
    BANNER = ("╭──╮\r\n│\x1b[38;2;215;119;87m▐▛█▜▌▘\x1b[0m│\r\n"
              "╰──╯\r\n").encode()

    def test_box_drawing_with_ge(self):
        t = vt.Terminal(22, 80)
        t.feed(self.BANNER)
        rows = [termapp.row_stream(t, r, ge=True) for r in range(3)]
        GE = ds3270.GE
        self.assertIn(bytes([GE, 0xC5, GE, 0xA2, GE, 0xA2, GE, 0xD5]),
                      rows[0])                           # ╭──╮ as ┌──┐
        self.assertIn(bytes([GE, 0x92, GE, 0x95, GE, 0x95, GE, 0x95,
                             GE, 0x91, GE, 0x93]), rows[1])  # ▐███▌▀
        sb = ds3270.ScreenBuffer(24, 80).apply(
            bytes([ds3270.CMD_WRITE, 0xC0]) + b"".join(rows))
        self.assertEqual(sb.line(0)[:4], "┌──┐")
        self.assertEqual(sb.line(1)[:8], "│▐███▌▀│")
        self.assertEqual(sb.line(2)[:4], "└──┘")
        self.assertEqual(sb.color_at(1, 2), termapp.YELLOW)

    def test_blocks_without_ge_are_solid_cells(self):
        t = vt.Terminal(22, 80)
        t.feed(self.BANNER)
        rows = [termapp.row_stream(t, r) for r in range(3)]
        self.assertNotIn(bytes([ds3270.GE]), b"".join(rows))
        sb = ds3270.ScreenBuffer(24, 80).apply(
            bytes([ds3270.CMD_WRITE, 0xC0]) + b"".join(rows))
        self.assertEqual(sb.line(0)[:4], "+--+")
        self.assertEqual(sb.line(1)[:8], "|     '|")
        for c in range(1, 6):
            self.assertEqual(sb.highlight_at(1, c), termapp.HL_REVERSE)
            self.assertEqual(sb.color_at(1, c), termapp.YELLOW)
        self.assertEqual(sb.highlight_at(1, 6), 0)

    def test_colours(self):
        A = vt.Attr
        self.assertEqual(termapp.map_attr(A()), (termapp.GREEN, 0))
        self.assertEqual(termapp.map_attr(A(bold=True)), (termapp.WHITE, 0))
        self.assertEqual(termapp.map_attr(A(fg=1)), (termapp.RED, 0))
        self.assertEqual(termapp.map_attr(A(fg=(215, 119, 87))),
                         (termapp.YELLOW, 0))        # Claude's orange
        self.assertEqual(termapp.map_attr(A(fg=(220, 40, 40))),
                         (termapp.RED, 0))
        self.assertEqual(termapp.map_attr(A(fg=(230, 180, 60))),
                         (termapp.YELLOW, 0))
        self.assertEqual(termapp.map_attr(A(fg=244)), (termapp.BLUE, 0))
        self.assertEqual(termapp.map_attr(A(fg=8)), (termapp.BLUE, 0))
        self.assertEqual(termapp.map_attr(A(dim=True)), (termapp.BLUE, 0))
        self.assertEqual(termapp.map_attr(A(bg=1)),
                         (termapp.RED, termapp.HL_REVERSE))
        self.assertEqual(termapp.map_attr(A(reverse=True)),
                         (termapp.GREEN, termapp.HL_REVERSE))
        self.assertEqual(termapp.map_attr(A(underline=True, fg=6)),
                         (termapp.TURQUOISE, termapp.HL_UNDERSCORE))

    def test_ebcdic(self):
        e = termapp.to_ebcdic
        self.assertEqual(e("A"), 0xC1)
        self.assertEqual(e("╭"), e("+"))
        self.assertEqual(e("─"), e("-"))
        self.assertEqual(e("│"), e("|"))
        self.assertEqual(e("é"), "é".encode("cp037")[0])
        self.assertEqual(e("ő"), e("o"))
        self.assertEqual(e("🙂"), e("?"))
        for ch in "\x00\x1b\x7f​":
            self.assertGreaterEqual(e(ch), 0x40)

    def test_row_stream_roundtrip(self):
        t = vt.Terminal(termapp.TROWS, termapp.COLS)
        t.feed("\x1b[31mred\x1b[m plain \x1b[44m bg \x1b[m ╰─❯".encode())
        sb = ds3270.ScreenBuffer().apply(
            bytes([ds3270.CMD_WRITE, 0xC0]) + termapp.row_stream(t, 0))
        self.assertEqual(sb.line(0).rstrip(), "red plain  bg  +->")
        self.assertEqual(sb.color_at(0, 0), termapp.RED)
        self.assertEqual(sb.color_at(0, 4), termapp.GREEN)
        self.assertEqual(sb.highlight_at(0, 11), termapp.HL_REVERSE)
        self.assertEqual(sb.color_at(0, 11), termapp.BLUE)
        stream = termapp.row_stream(t, 0)
        self.assertTrue(all(b >= 0x40 for b in _graphics(stream)))

    def test_full_reverse_row_leaves_attributes_plain(self):
        """A tmux status bar fills its row in reverse video: what is
        written after it (the status line, ===>) must not inherit it."""
        t = vt.Terminal(termapp.TROWS, termapp.COLS)
        t.feed(b"\x1b[%d;1H\x1b[7m" % termapp.TROWS
               + b"x" * termapp.COLS + b"\x1b[m")
        r = termapp.TROWS - 1
        tail = bytes([ds3270.SBA]) + ds3270.enc_addr((r + 1) * termapp.COLS) \
            + b"\xc1"
        sb = ds3270.ScreenBuffer().apply(
            bytes([ds3270.CMD_WRITE, 0xC0]) + termapp.row_stream(t, r) + tail)
        self.assertEqual(sb.highlight_at(r, 0), termapp.HL_REVERSE)
        self.assertEqual(sb.highlight_at(r + 1, 0), termapp.HL_DEFAULT)

    def test_blank_row_is_short(self):
        t = vt.Terminal(termapp.TROWS, termapp.COLS)
        self.assertLessEqual(len(termapp.row_stream(t, 5)), 12)


def _graphics(stream):
    """The character bytes of a Write order stream (orders skipped)."""
    out, i = [], 0
    while i < len(stream):
        b = stream[i]
        if b == ds3270.SBA:
            i += 3
        elif b == ds3270.SA:
            i += 3
        elif b == ds3270.RA:
            out.append(stream[i + 3])
            i += 4
        else:
            out.append(b)
            i += 1
    return out


def raw_screen(stream):
    """The raw buffer bytes one Erase/Write leaves (SBA and SF only):
    a list of 1920 byte values, with "SF" where a field attribute is."""
    buf = [0x40] * 1920
    pos, i = 0, 2
    while i < len(stream):
        b = stream[i]
        if b == ds3270.SBA:
            pos = ds3270.dec_addr(stream[i + 1:i + 3])
            i += 3
        elif b == ds3270.SF:
            buf[pos] = "SF"
            pos, i = (pos + 1) % 1920, i + 2
        elif b == ds3270.IC:
            i += 1
        else:
            buf[pos] = b
            pos, i = (pos + 1) % 1920, i + 1
    return buf


class GatewayRig(Rig):
    def __init__(self, term=None, **cfg):
        self.procs = []
        term = term or TermConfig()
        if term.spawn is None:
            term.spawn = self._spawn
        cfg.setdefault("uss", True)
        super().__init__(Config(term=term, **cfg))

    def _spawn(self, argv, rows, cols, term):
        p = FakeProc(argv, rows, cols, term)
        self.procs.append(p)
        return p

    @property
    def lu(self):
        return next(iter(next(iter(self.host.pus.values())).lus.values()))

    @property
    def app(self):
        return self.lu.app

    def logon(self, text):
        self.pc.snf += 1
        th = TH(daf=0x00, oaf=0x02, snf=self.pc.snf)
        self.pc.link.send_data(PIU(th, RH(cat=sna.CAT_FMD, dr1=True),
                                   text.encode("cp037")).encode())
        self.pump()

    def output(self, data, settle=1.0):
        self.app.on_output(data)
        self.advance(settle)

    def enter(self, text="", aid=0x7D):
        self.pc.type_enter(text, field_addr=INPUT, aid=aid)
        self.pump()


class GatewayTests(unittest.TestCase):
    def connect(self, **kw):
        rig = GatewayRig(**kw)
        rig.bring_up()
        rig.logon("LOGON APPLID(SSH) DATA(user@devbox)")
        rig.advance(1.0)
        return rig

    def test_uss_lists_the_gateway(self):
        rig = GatewayRig()
        rig.bring_up()
        self.assertIn("LOGON APPLID(SSH) DATA(user@host)", rig.pc.screens[-1])

    def test_logon_starts_ssh(self):
        rig = self.connect()
        argv = rig.procs[0].argv
        self.assertEqual((argv[0], argv[-1]), ("ssh", "user@devbox"))
        self.assertIn("ControlMaster=auto", argv)      # shared for IND$FILE
        self.assertEqual(rig.procs[0].size, (22, 80))
        self.assertIn(sna.build_bind("SSH")[-5:-1], rig.pc.bind_rus[-1])
        self.assertIn("===>", rig.pc.screens[-1])
        self.assertIn("12=Ctrl", rig.pc.screens[-1])
        self.assertTrue(rig.pc.host_may_send is False)  # keyboard unlocked
        self.assertEqual(rig.pc.violations, [])

    def test_output_with_colour(self):
        rig = self.connect()
        rig.pc.press(0x6E)                    # PA2: host gets the direction
        rig.pump()
        rig.output(b"\x1b[32mhello\x1b[0m \x1b[1;31mworld\x1b[m\r\n$ ")
        self.assertEqual(rig.pc.buffer.line(0).rstrip(), "hello world")
        self.assertEqual(rig.pc.buffer.line(1).rstrip(), "$")
        self.assertEqual(rig.pc.buffer.color_at(0, 6), termapp.RED)
        self.assertEqual(rig.pc.violations, [])

    def test_enter_sends_text_then_return(self):
        rig = self.connect()
        p = rig.procs[0]
        rig.enter("ls -l")
        self.assertEqual(p.written, [b"ls -l"])
        rig.advance(0.2)
        self.assertEqual(p.written, [b"ls -l", b"\r"])
        rig.enter("")
        rig.advance(0.2)
        self.assertEqual(p.written[-1], b"\r")

    def test_pf_keys(self):
        rig = self.connect()
        p = rig.procs[0]
        for aid in (0xF3, 0x6C, 0xF4, 0xF5, 0xF7):    # PF3 PA1 PF4 PF5 PF7
            rig.pc.press(aid)
            rig.pump()
            rig.advance(1.0)
        self.assertEqual(p.written, [b"\x1b", b"\x03", b"\t", b"\x1b[Z",
                                     b"\x1b[A"])
        rig.app.on_output(b"\x1b[?1h")                 # application cursor
        rig.pc.press(0xF8)
        rig.pump()
        self.assertEqual(p.written[-1], b"\x1bOB")

    def test_pf12_sends_control_keys(self):
        rig = self.connect()
        rig.enter("x", aid=0x7C)                       # PF12
        rig.advance(0.5)
        rig.enter("Xc", aid=0x7C)                      # Ctrl-X Ctrl-C
        rig.advance(0.5)
        rig.pc.press(0x7C)                             # nothing typed
        rig.pump()
        rig.advance(0.5)
        self.assertEqual(rig.procs[0].written, [b"\x18", b"\x18\x03"])
        self.assertEqual(termapp.ctrl_keys(" @[\\]^_?"),
                         b"\x00\x00\x1b\x1c\x1d\x1e\x1f\x7f")
        self.assertEqual(termapp.ctrl_keys("1é"), "1é".encode())
        self.assertLessEqual(len(termapp.KEY_HELP), termapp.COLS - 1)

    def test_text_before_a_pf_key(self):
        rig = self.connect()
        rig.enter("y", aid=0xF2)                       # PF2: no Return
        rig.advance(0.5)
        self.assertEqual(rig.procs[0].written, [b"y"])

    def test_holds_direction_while_output_flows(self):
        rig = self.connect()
        rig.enter("make")
        sends_before = len(rig.pc.raw_streams)
        for i in range(20):                    # 2 s of steady output
            rig.app.on_output(b"line %d\r\n" % i)
            rig.advance(0.1)
            self.assertTrue(rig.pc.host_may_send)      # keyboard still locked
        self.assertGreater(len(rig.pc.raw_streams) - sends_before, 3)
        rig.advance(1.0)                               # quiet: keyboard back
        self.assertFalse(rig.pc.host_may_send)
        self.assertIn("line 19", rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])

    def test_max_hold_gives_keyboard_back(self):
        rig = self.connect(term=TermConfig(max_hold=1.0))
        rig.enter("yes")
        for i in range(15):
            rig.app.on_output(b"y\r\n")
            rig.advance(0.1)
        self.assertFalse(rig.pc.host_may_send)
        self.assertEqual(rig.pc.violations, [])

    def test_late_output_waits_for_a_key(self):
        rig = self.connect()
        n = len(rig.pc.raw_streams)
        rig.output(b"late news")
        self.assertEqual(len(rig.pc.raw_streams), n)   # nothing sent
        rig.pc.press(0x6E)                             # PA2
        rig.pump()
        rig.advance(1.0)
        self.assertIn("late news", rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])

    def test_free_flow_writes_anyway(self):
        rig = self.connect(term=TermConfig(flow="free"))
        n = len(rig.pc.raw_streams)
        rig.output(b"late news")
        self.assertEqual(len(rig.pc.raw_streams), n + 1)
        self.assertIn("late news", rig.pc.screens[-1])

    def test_free_flow_refused_falls_back_to_lock(self):
        rig = self.connect(term=TermConfig(flow="free"))
        rig.pc.refuse_out_of_turn = True             # what OS/2 CM does
        with self.assertLogs("snahost", level="WARNING"):
            rig.output(b"late news")
        self.assertEqual(rig.app.flow, "lock")
        self.assertNotIn("late news", rig.pc.screens[-1])
        n = len(rig.pc.violations)
        rig.output(b" and more")
        self.assertEqual(len(rig.pc.violations), n)  # no more out of turn
        rig.pc.press(0x6E)                           # PA2
        rig.pump()
        rig.advance(1.0)
        self.assertIn("late news and more", rig.pc.screens[-1])

    def test_input_field_cleared_after_enter(self):
        rig = self.connect()
        rig.pc.buffer.chars[INPUT:INPUT + 5] = list("ls -l")   # as typed
        rig.enter("ls -l")
        rig.advance(1.0)
        self.assertEqual(rig.pc.buffer.line(23)[6:].strip(), "")

    def test_password_prompt_hides_input(self):
        rig = self.connect()
        hidden_sf = (bytes([ds3270.SBA]) + ds3270.enc_addr(termapp.INPUT_SF)
                     + bytes([ds3270.SF, ds3270.enc_attr(ds3270.A_NODISP)]))
        rig.pc.press(0x6E)
        rig.pump()
        n = len(rig.pc.raw_streams)
        rig.procs[0].hide = True
        rig.output(b"user@devbox's password: ")
        self.assertTrue(any(hidden_sf in x for x in rig.pc.raw_streams[n:]))
        self.assertFalse(rig.pc.host_may_send)

    def test_password_never_logged(self):
        rig = self.connect()
        rig.procs[0].hide = True
        rig.output(b"user@devbox's password: ")
        with self.assertLogs("snahost", level="INFO") as logs:
            rig.enter("Sekr1tPw")
        text = "\n".join(logs.output)
        secret = "Sekr1tPw".encode("cp037").hex()
        self.assertNotIn("Sekr1tPw", text)
        self.assertNotIn(secret, text)
        self.assertIn("8 characters hidden", text)
        self.assertIn(b"Sekr1tPw", b"".join(rig.procs[0].written))

    def test_program_exit_then_logoff(self):
        rig = self.connect()
        rig.app.on_output(b"bye\r\n")
        rig.app._ended("exit 0")
        rig.pc.press(0x6E)
        rig.pump()
        rig.advance(1.0)
        self.assertIn("Session ended (exit 0)", rig.pc.screens[-1])
        self.assertTrue(rig.procs[0].closed)
        rig.enter("")
        self.assertEqual(rig.pc.requests[-2:], ["UNBIND", "data"])
        self.assertIn("Logged off", rig.pc.screens[-1])

    def test_unbind_from_terminal_closes_program(self):
        rig = self.connect()
        rig.pc.snf += 1
        daf, oaf, odai = rig.pc.lulu
        rig.pc.link.send_data(PIU(TH(daf=oaf, oaf=daf, snf=rig.pc.snf),
                                  sna.sc_rh(), sna.UNBIND_NORMAL).encode())
        rig.pump()
        self.assertTrue(rig.procs[0].closed)

    def _cut_client(self, rig):
        """Play CM's part as x3270's ft_cut.c does: read each host frame
        from the screen, decode data frames, answer ENTER."""
        from snahost import indfile as f
        sels = [q[0] for q in f.QUADRANTS]
        out, q, codes = bytearray(), -1, []
        for _ in range(1000):
            for _ in range(100):                        # the fetch thread
                x = rig.app.xfer
                if x is None or x.fetch is None or x.fetch.done:
                    break
                time.sleep(0.01)
            rig.advance(0.1)
            if rig.app.xfer is not None and rig.app.xfer.state in (
                    "START", "QUERY", "READY"):
                continue                                # query, fetch
            scr = rig.pc.screens and raw_screen(rig.pc.raw_streams[-1])
            if rig.app.xfer is None:
                break
            self.assertEqual(scr[f.O_SF], "SF")
            kind = scr[0]
            if kind == f.FT_CONTROL_CODE:
                code = scr[2] << 8 | scr[3]
                codes.append(code)
                if code == f.SC_HOST_ACK:
                    q = -1
            elif kind == f.FT_DATA:
                n = (f.TABLE6.index(bytes([scr[3]]).decode("cp037")) << 6
                     | f.TABLE6.index(bytes([scr[4]]).decode("cp037")))
                raw = bytes(scr[5:5 + n])
                cs = 0
                for b in raw:
                    cs ^= b
                self.assertEqual(scr[2], f.to6(cs))
                if raw != f.EOF_DATA:
                    for c in raw:
                        while True:
                            if q < 0:
                                q = sels.index(c)
                                break
                            ch = bytes([c]).decode("cp037")
                            if ch not in f.ALPHAS:
                                q = -1
                                continue
                            ix = f.ALPHAS.index(ch)
                            if (q != f.OTHER_2 and c != f.XLATE_NULL
                                    and not f.QUADRANTS[q][1][ix]):
                                q = -1
                                continue
                            out.append(f.QUADRANTS[q][1][ix])
                            break
            self.assertTrue(rig.pc.host_may_send is False)
            rig.pc.press(0x7D)                          # ENTER = ack
            rig.pump()
        return bytes(out), codes

    def test_ind_file_get(self):
        data = bytes(range(256)) * 30 + b"MZ hello"     # ~7.7 KB, 5 frames
        seen = []

        def fetch(argv):
            seen.append(argv)
            return 0, data, b""
        rig = self.connect(term=TermConfig(xfer_mode="cut", fetch=fetch))
        rig.enter("IND$FILE GET '~/OS2_APP/BUILD/HELLOPM.EXE' BINARY")
        got, codes = self._cut_client(rig)
        self.assertEqual(got, data)
        from snahost import indfile as f
        self.assertEqual(codes, [f.SC_HOST_ACK, f.SC_XFER_COMPLETE])
        self.assertIn("~/'os2_app/build/hellopm.exe'", seen[0][-1])
        self.assertEqual(seen[0][-2], "user@devbox")
        self.assertEqual(rig.procs[0].written, [])      # never typed
        rig.advance(1.0)                                # terminal is back
        self.assertIn("file transfer: %d bytes sent" % len(data),
                      rig.pc.screens[-1])
        self.assertIn("===>", rig.pc.screens[-1])
        self.assertFalse(rig.pc.host_may_send)          # keyboard unlocked
        rig.enter("ls")
        rig.advance(0.5)
        self.assertEqual(rig.procs[0].written, [b"ls", b"\r"])

    def test_ind_file_frames_match_real_hosts(self):
        """The first screen, byte for byte as the VM/370 host in x3270's
        trace (s3270/Test/ft_cut.trc) and the MVS 3.8 IND$FILE write it."""
        from snahost import indfile as f
        self.assertEqual(
            f.frame_stream(f.control_frame(0, f.SC_HOST_ACK)).hex(),
            "f5c2115d7f114040c3818181" "40" "115d7a1dc113000000001d7c")
        done = f.control_frame(5, f.SC_XFER_COMPLETE,
                               "TRANS03File transfer complete$")
        self.assertEqual(len(done), 4 + 69)
        self.assertTrue(done[4:].decode("cp037").startswith(
            "TRANS03File transfer complete$"))

    def test_xfer_eb_ends_the_bracket(self):
        rig = self.connect()
        sent = []
        pu = rig.lu.pu
        real = pu.send_chain
        pu.send_chain = lambda *a, **k: (sent.append(k), real(*a, **k))
        rig.lu.send_3270(b"\xf5\xc2", eb=True)
        self.assertTrue(sent[-1]["eb"])
        self.assertFalse(sent[-1]["cd"])
        self.assertTrue(rig.lu.need_bb)                 # next one begins

    def test_ind_file_queries_before_the_first_frame(self):
        """As the real hosts in x3270's traces do: Read Partition Query
        first, the CUT frame once the Query Reply is in."""
        rig = self.connect(term=TermConfig(
            xfer_mode="cut", fetch=lambda a: (0, b"x", b"")))
        n = len(rig.pc.raw_streams)
        rig.enter("IND$FILE GET 'A.EXE' BINARY")
        time.sleep(0.05)                                # the fetch thread
        rig.advance(1.0)
        self.assertEqual(rig.pc.requests.count("WSF"), 1)
        self.assertEqual(len(rig.pc.raw_streams), n + 1)
        self.assertEqual(raw_screen(rig.pc.raw_streams[-1])[0], 0xC3)
        self.assertIsNone(rig.lu.caps)                  # not the session's
        self.assertEqual(rig.pc.violations, [])

    def test_ind_file_unanswered_gives_the_terminal_back(self):
        rig = self.connect(term=TermConfig(
            xfer_mode="cut", fetch=lambda a: (0, b"x", b"")))
        rig.enter("IND$FILE GET 'A.EXE' BINARY")
        time.sleep(0.05)
        rig.advance(1.5)                                # first frame sent
        self.assertIsNotNone(rig.app.xfer)
        rig.advance(11.0)                               # CM gave up
        with self.assertLogs("snahost", level="WARNING"):
            rig.pc.press(0x7D)                          # a person's Enter
            rig.pump()
        self.assertIsNone(rig.app.xfer)
        rig.advance(1.0)
        self.assertIn("abandoned", rig.pc.screens[-1])
        self.assertIn("===>", rig.pc.screens[-1])

    def test_ind_file_get_dft(self):
        """DFT mode against a client that answers as x3270's ft_dft.c:
        open ack, an insert ack with a record number per record, close
        ack; data on FT:DATA, then the TRANS03 message on FT:MSG."""
        from snahost import indfile as f
        data = bytes(range(256)) * 9 + b"end"          # 2307 bytes, 3 records
        rig = self.connect(term=TermConfig(fetch=lambda a: (0, data, b""),
                                           xfer_mode="dft"))
        pc = rig.pc
        got, chans, msgs = bytearray(), [], []
        rec = [0]

        def answer(piu):
            ru = bytes(pc.chain)
            daf, oaf, odai = pc.lulu
            if ru[1:6] == bytes([0x00, 0x05, 0x01, 0xFF, 0x02]):  # query
                reply = pc.query_reply
            else:
                self.assertEqual(ru[1:7], f.DFT_PREFIX)
                i, kind = 7, None
                while i < len(ru):
                    n = int.from_bytes(ru[i:i + 2], "big")
                    body = ru[i + 2:i + n]
                    t = int.from_bytes(body[1:3], "big")
                    if t == f.DFT_OPEN:
                        self.assertEqual(body[24:26], b"\x03\x09")
                        chans.append(body[26:].decode("ascii"))
                        kind = 0x0009
                    elif t == f.DFT_DATA_INSERT:
                        part = body[8:]
                        self.assertEqual(int.from_bytes(body[6:8], "big"),
                                         len(part) + 5)
                        if chans[-1] == "FT:DATA":
                            got.extend(part)
                        else:
                            msgs.append(part)
                        kind = 0x4705
                    elif t == f.DFT_CLOSE:
                        kind = 0x4109
                    i += n
                body = bytes([0xD0]) + kind.to_bytes(2, "big")
                if kind == 0x4705:
                    rec[0] += 1
                    body += bytes([0x63, 0x06]) + rec[0].to_bytes(4, "big")
                reply = bytes([0x88]) + (len(body) + 2).to_bytes(2, "big") \
                    + body
            pc.snf += 1
            pc.link.send_data(PIU(TH(daf=oaf, oaf=daf, snf=pc.snf,
                                     odai=odai),
                                  RH(cat=sna.CAT_FMD, dr1=True, eri=True,
                                     cdi=True), reply).encode())
            pc.host_may_send = True
        pc._answer_query = answer
        rig.enter("IND$FILE GET 'HELLOPM.EXE' BINARY")
        for _ in range(50):
            time.sleep(0.01)
            rig.advance(0.2)
            if rig.app.xfer is None:
                break
        self.assertIsNone(rig.app.xfer)
        self.assertEqual(bytes(got), data)
        self.assertEqual(chans, ["FT:DATA", "FT:MSG "])
        self.assertEqual(msgs[0], b"TRANS03 File transfer complete")
        rig.advance(1.0)
        self.assertIn("file transfer: 2307 bytes sent", rig.pc.screens[-1])
        self.assertFalse(rig.pc.host_may_send)

    def _dft_pc(self, rig, upload=b"", record=1000, msg_close=True):
        """Answer the host's DFT fields as x3270's ft_dft.c does; returns
        (opened channels, inserted message texts).  msg_close=False: like
        OS/2 1.3 CM, never answer the Close of FT:MSG; "refuse": like IBM
        PCOMM 4.0, refuse it with -RSP 1003.  self.closes lists the
        channel of each Close."""
        from snahost import indfile as f
        pc = rig.pc
        chans, msgs = [], []
        self.closes = []
        state = {"rec": 0, "sent": 0}

        def reply(body):
            daf, oaf, odai = pc.lulu
            ru = bytes([0x88]) + (len(body) + 2).to_bytes(2, "big") + body
            pc.snf += 1
            pc.link.send_data(PIU(TH(daf=oaf, oaf=daf, snf=pc.snf,
                                     odai=odai),
                                  RH(cat=sna.CAT_FMD, dr1=True, eri=True,
                                     cdi=True), ru).encode())
            pc.host_may_send = True

        def answer(piu):
            ru = bytes(pc.chain)
            if ru[1:6] == bytes([0x00, 0x05, 0x01, 0xFF, 0x02]):  # query
                daf, oaf, odai = pc.lulu
                pc.snf += 1
                pc.link.send_data(PIU(TH(daf=oaf, oaf=daf, snf=pc.snf,
                                         odai=odai),
                                      RH(cat=sna.CAT_FMD, dr1=True,
                                         eri=True, cdi=True),
                                      pc.query_reply).encode())
                pc.host_may_send = True
                return
            self.assertEqual(ru[1:7], f.DFT_PREFIX)
            i, out = 7, None
            while i < len(ru):
                n = int.from_bytes(ru[i:i + 2], "big")
                body = ru[i + 2:i + n]
                t = int.from_bytes(body[1:3], "big")
                if t == f.DFT_OPEN:
                    chans.append(body[body.index(b"\x03\x09") + 2:]
                                 .decode("ascii"))
                    out = bytes([0xD0, 0x00, 0x09])
                elif t == f.DFT_DATA_INSERT:
                    msgs.append(body[8:])
                    state["rec"] += 1
                    out = (bytes([0xD0, 0x47, 0x05, 0x63, 0x06])
                           + state["rec"].to_bytes(4, "big"))
                elif t == 0x4611:                         # Get
                    part = upload[state["sent"]:state["sent"] + record]
                    if not part:
                        out = bytes([0xD0, 0x46, 0x08, 0x69, 0x04,
                                     0x22, 0x00])
                    else:
                        state["sent"] += len(part)
                        state["rec"] += 1
                        out = (bytes([0xD0, 0x46, 0x05, 0x63, 0x06])
                               + state["rec"].to_bytes(4, "big")
                               + bytes([0xC0, 0x80, 0x61])
                               + (len(part) + 5).to_bytes(2, "big") + part)
                elif t == f.DFT_CLOSE:
                    self.closes.append(chans[-1])
                    if msg_close == "refuse" and chans[-1] == "FT:MSG ":
                        pc.link.send_data(sna.negative_response(
                            piu, 0x10030000).encode())
                    elif piu.rh.cdi and (msg_close is True
                                         or chans[-1] != "FT:MSG "):
                        out = bytes([0xD0, 0x41, 0x09])
                i += n
            if out is not None:
                reply(out)
        pc._answer_query = answer
        return chans, msgs

    def _run_xfer(self, rig, command):
        rig.enter(command)
        for _ in range(100):
            time.sleep(0.01)
            rig.advance(0.2)
            if rig.app.xfer is None:
                break
        self.assertIsNone(rig.app.xfer)
        rig.advance(1.0)

    def test_ind_file_put_dft(self):
        upload = bytes(range(256)) * 9 + b"tail"        # 2308 bytes
        stored = []

        def runner(argv, input=None):
            stored.append((argv, input))
            return 0, b"", b""
        rig = self.connect(term=TermConfig(fetch=runner))
        chans, msgs = self._dft_pc(rig, upload)
        self._run_xfer(rig, "IND$FILE PUT '~/OS2_APP/SRC/HELLO.C' BINARY")
        argv, body = stored[0]
        self.assertEqual(body, upload)
        self.assertEqual(argv[-1], "cat > ~/'os2_app/src/hello.c'")
        self.assertEqual(argv[-2], "user@devbox")
        self.assertEqual(chans, ["FT:DATA", "FT:MSG "])
        self.assertEqual(msgs, [b"TRANS03 File transfer complete"])
        self.assertIn("file transfer: 2308 bytes received",
                      rig.pc.screens[-1])
        self.assertFalse(rig.pc.host_may_send)

    def test_second_transfer_when_cm_skips_the_last_close_reply(self):
        """CM never answers the FT:MSG Close; the next SEND must still
        start (it used to be taken as 'CM stopped answering')."""
        stored = []

        def runner(argv, input=None):
            stored.append(input)
            return 0, b"", b""
        rig = self.connect(term=TermConfig(fetch=runner,
                                           xfer_msg_close="nocd"))
        self._dft_pc(rig, b"first", msg_close=False)
        self._run_xfer(rig, "IND$FILE PUT 'A.BIN' BINARY")
        self.assertEqual(stored, [b"first"])
        # redrawn at once, without waiting for a key: the command CM typed
        # into the input field is gone before the person types again
        self.assertIn("file transfer: 5 bytes received", rig.pc.screens[-1])
        self.assertNotIn("IND$FILE", rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])
        self.assertFalse(rig.pc.host_may_send)
        rig.advance(30.0)                   # the person takes a while
        self._dft_pc(rig, b"second", msg_close=False)
        self._run_xfer(rig, "IND$FILE PUT 'B.BIN' BINARY")
        self.assertEqual(stored, [b"first", b"second"])

    def _two_puts(self, msg_close_mode, pc_close):
        stored = []

        def runner(argv, input=None):
            stored.append(input)
            return 0, b"", b""
        rig = self.connect(term=TermConfig(fetch=runner,
                                           xfer_msg_close=msg_close_mode))
        for data, name in ((b"first", "A.BIN"), (b"second", "B.BIN")):
            self._dft_pc(rig, data, msg_close=pc_close)
            self._run_xfer(rig, "IND$FILE PUT '%s' BINARY" % name)
        self.assertEqual(stored, [b"first", b"second"])
        self.assertEqual(rig.pc.violations, [])
        return rig

    def test_msg_close_cd_waits_for_the_answer(self):
        rig = self._two_puts("cd", True)                # x3270-like PC
        self.assertEqual(self.closes, ["FT:DATA", "FT:MSG "])
        self.assertIn("file transfer: 6 bytes received", rig.pc.screens[-1])
        self.assertNotIn("IND$FILE", rig.pc.screens[-1])

    def test_msg_close_cd_refused_like_pcomm(self):
        self._two_puts("cd", "refuse")

    def test_msg_close_skip(self):
        rig = self._two_puts("skip", "refuse")
        self.assertEqual(self.closes, ["FT:DATA"])      # no FT:MSG Close
        self.assertIn("file transfer: 6 bytes received", rig.pc.screens[-1])
        self.assertNotIn("IND$FILE", rig.pc.screens[-1])
        self.assertFalse(rig.pc.host_may_send)

    def test_msg_close_auto_follows_the_xid(self):
        from test_loopback import SessionTests
        rig = self._two_puts("auto", "refuse")         # rig's PC: XID0 type 2
        self.assertEqual(rig.lu.msg_close_auto, "skip")
        self.assertEqual(self.closes, ["FT:DATA"])
        rig.lu.pu.peer_xid = SessionTests.CM_XID3          # OS/2 1.3 CM
        self.assertEqual(rig.lu.msg_close_auto, "nocd")

    def test_msg_close_nocd_refused_like_pcomm(self):
        rig = self._two_puts("nocd", "refuse")
        self.assertIn("file transfer: 6 bytes received", rig.pc.screens[-1])

    def test_ind_file_put_ascii_append_and_write_error(self):
        stored = []

        def runner(argv, input=None):
            stored.append((argv, input))
            return 1, b"", b"Permission denied"
        rig = self.connect(term=TermConfig(fetch=runner))
        text = "caf\u00e9 one\r\nline two\r\n\x1a".encode("cp437")
        chans, msgs = self._dft_pc(rig, text, record=7)
        self._run_xfer(rig, "IND$FILE PUT 'NOTES.TXT' ASCII CRLF APPEND")
        argv, body = stored[0]
        self.assertEqual(body, "caf\u00e9 one\nline two\n".encode())
        self.assertEqual(argv[-1], "cat >> 'notes.txt'")
        self.assertTrue(msgs[0].startswith(b"TRANS00 snahost: cannot write"))
        self.assertIn("Permission denied", rig.pc.screens[-1])

    def test_ind_file_get_ascii_dft(self):
        """ASCII: the host translates, so the PC gets code page 437, with
        CR LF line ends only when CRLF is given."""
        text = "caf\u00e9\nline two\n".encode()
        for opts, want in (("ASCII CRLF", b"caf\x82\r\nline two\r\n"),
                           ("ASCII", b"caf\x82\nline two\n")):
            rig = self.connect(term=TermConfig(
                fetch=lambda a, input=None: (0, text, b"")))
            chans, msgs = self._dft_pc(rig)
            self._run_xfer(rig, "IND$FILE GET 'NOTES.TXT' " + opts)
            self.assertEqual(b"".join(msgs[:-1]), want)
            self.assertEqual(msgs[-1], b"TRANS03 File transfer complete")

    def test_text_from_pc_without_crlf_keeps_bytes(self):
        from snahost import indfile as f
        recs = [b"a\r\n", b"b\x1a"]
        self.assertEqual(f.text_from_pc(recs, False), b"a\r\nb\x1a")

    def test_scrollback(self):
        rig = self.connect()
        rig.output(b"".join(b"line %d\r\n" % i for i in range(60)))
        self.assertEqual(len(rig.app.vt.history), 60 - 21)  # 22 rows, 1 blank
        rig.pc.press(0xC7)                              # PF19: back a page
        rig.pump()
        rig.advance(1.0)
        scr = rig.pc.screens[-1].split("\n")
        self.assertEqual(scr[0].strip(), "line 19")
        self.assertIn("Scrollback: lines 20-41 of 61", rig.pc.screens[-1])
        self.assertEqual(rig.procs[0].written, [])      # nothing sent
        rig.pc.press(0xC7)
        rig.pump()
        rig.advance(1.0)
        self.assertEqual(rig.pc.screens[-1].split("\n")[0].strip(), "line 0")
        rig.app.on_output(b"more\r\n")               # output meanwhile
        rig.pc.press(0xC8)                              # PF20: forward
        rig.pump()
        rig.advance(1.0)
        self.assertEqual(rig.pc.screens[-1].split("\n")[0].strip(),
                         "line 20")
        rig.enter("ls")                                 # any key: live
        rig.advance(1.0)
        self.assertEqual(rig.app.scroll, 0)
        self.assertEqual(rig.procs[0].written, [b"ls", b"\r"])
        self.assertNotIn("Scrollback", rig.pc.screens[-1])
        self.assertIn("more", rig.pc.screens[-1])

    def test_scrollback_empty_and_key_help_pages(self):
        rig = self.connect()
        rig.pc.press(0xC7)
        rig.pump()
        rig.advance(1.0)
        self.assertIn("nothing has scrolled off yet", rig.pc.screens[-1])
        rig.pc.press(0xF1)                              # PF1: page 2
        rig.pump()
        rig.advance(1.0)
        self.assertIn("PF19/20=Scroll", rig.pc.screens[-1])
        for _ in range(2):                              # info, then keys
            rig.pc.press(0xF1)
            rig.pump()
            rig.advance(1.0)
        self.assertIn("13=Watch", rig.pc.screens[-1])

    def test_alt_screen_lines_are_not_history(self):
        t = vt.Terminal(22, 80)
        t.feed(b"\x1b[?1049h" + b"x\r\n" * 50 + b"\x1b[?1049l")
        self.assertEqual(len(t.history), 0)

    def test_ind_file_missing_file_aborts(self):
        rig = self.connect(term=TermConfig(
            xfer_mode="cut",
            fetch=lambda argv: (1, b"", b"cat: No such file")))
        rig.enter("IND$FILE GET 'NOPE.EXE' BINARY")
        got, codes = self._cut_client(rig)
        from snahost import indfile as f
        self.assertEqual(codes, [f.SC_ABORT_FILE])
        rig.advance(1.0)
        self.assertIn("cannot read nope.exe", rig.pc.screens[-1])

    def test_ind_file_put_is_refused_cleanly(self):
        rig = self.connect(term=TermConfig(
            xfer_mode="cut", fetch=lambda a: (0, b"", b"")))
        rig.enter("IND$FILE PUT 'X.TXT' ASCII CRLF")
        _, codes = self._cut_client(rig)
        from snahost import indfile as f
        self.assertEqual(codes, [f.SC_ABORT_FILE])

    def test_shutdown_and_link_loss_close_programs(self):
        rig = self.connect()
        rig.host.close_apps()                          # every way out
        self.assertTrue(rig.procs[0].closed)
        rig.host.close_apps()                          # safe twice
        rig2 = self.connect()
        pu = next(iter(rig2.host.pus.values()))
        pu._link_down("test")                          # PS/2 vanished
        self.assertTrue(rig2.procs[0].closed)

    def test_asks_for_destination(self):
        rig = GatewayRig()
        rig.bring_up()
        rig.logon("LOGON APPLID(SSH)")
        rig.advance(1.0)
        self.assertIn("user@host", rig.pc.screens[-1])
        self.assertEqual(rig.procs, [])
        rig.enter("-oProxyCommand=evil")
        rig.advance(1.0)
        self.assertEqual(rig.procs, [])
        self.assertIn("doesn't look like", rig.pc.screens[-1])
        rig.enter("someone@devbox.local")
        rig.advance(1.0)
        argv = rig.procs[0].argv
        self.assertEqual((argv[0], argv[-1]), ("ssh", "someone@devbox.local"))

    def test_unknown_applid(self):
        rig = GatewayRig()
        rig.bring_up()
        rig.logon("LOGON APPLID(TSO)")
        self.assertIn("APPLID TSO is not available", rig.pc.screens[-1])
        self.assertNotIn("BIND", rig.pc.requests)

    def test_snahost_still_reachable(self):
        rig = GatewayRig()
        rig.bring_up()
        rig.logon("LOGON APPLID(SNAHOST)")
        self.assertIn("Session bound", rig.pc.screens[-1])

    def test_clear_redraws_everything(self):
        rig = self.connect()
        rig.pc.press(0x6E)
        rig.pump()
        rig.output(b"keep me")
        rig.pc.press(0x6D)                     # CLEAR
        rig.pc.buffer.clear()
        rig.pump()
        n = len(rig.pc.raw_streams)
        rig.advance(1.0)
        self.assertEqual(rig.pc.raw_streams[n][0], ds3270.CMD_ERASE_WRITE)
        self.assertIn("keep me", rig.pc.screens[-1])
        self.assertIn("===>", rig.pc.screens[-1])

    def test_attn_signal_unlocks(self):
        rig = self.connect()
        rig.enter("busy")
        rig.app.on_output(b"working")
        rig.advance(0.1)
        self.assertTrue(rig.pc.host_may_send)
        rig.pc.snf += 1
        daf, oaf, odai = rig.pc.lulu
        rig.pc.link.send_data(PIU(
            TH(daf=oaf, oaf=daf, snf=rig.pc.snf, efi=True),
            RH(cat=sna.CAT_DFC, fi=True, dr1=True),
            bytes([0xC9, 0x00, 0x01, 0x00, 0x00])).encode())
        rig.pump()
        self.assertFalse(rig.pc.host_may_send)

    @staticmethod
    def attn(rig):
        rig.pc.snf += 1
        daf, oaf, odai = rig.pc.lulu
        rig.pc.link.send_data(PIU(
            TH(daf=oaf, oaf=daf, snf=rig.pc.snf, efi=True),
            RH(cat=sna.CAT_DFC, fi=True, dr1=True),
            bytes([0xC9, 0x00, 0x01, 0x00, 0x00])).encode())
        rig.pump()

    def test_pf13_watches_through_pauses_until_attn(self):
        rig = self.connect()
        rig.enter("top", aid=0xC1)                     # PF13
        rig.advance(0.1)
        self.assertEqual(rig.procs[0].written, [b"top", b"\r"])
        self.assertIn("Watching", rig.pc.screens[-1])
        for i in range(5):                             # a frame a second
            rig.app.on_output(b"\x1b[Hframe %d" % i)
            rig.advance(1.0)
            self.assertTrue(rig.pc.host_may_send)      # keyboard locked
            self.assertIn("frame %d" % i, rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])
        self.attn(rig)
        self.assertFalse(rig.pc.host_may_send)         # keyboard back
        self.assertNotIn("Watching", rig.pc.screens[-1])
        rig.app.on_output(b"\x1b[Hframe 9")            # back to normal:
        rig.advance(1.0)                               # held for a key
        self.assertNotIn("frame 9", rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])

    def test_pf13_with_nothing_typed_just_watches(self):
        rig = self.connect()
        rig.pc.press(0xC1)
        rig.pump()
        rig.advance(2.0)
        self.assertEqual(rig.procs[0].written, [])
        self.assertTrue(rig.pc.host_may_send)
        self.assertTrue(rig.app.watching)

    def test_watch_ends_when_program_exits(self):
        rig = self.connect()
        rig.enter("make", aid=0xC1)
        rig.advance(0.5)
        rig.app._ended("exit 0")
        rig.advance(1.0)
        self.assertFalse(rig.app.watching)
        self.assertFalse(rig.pc.host_may_send)
        self.assertIn("Session ended (exit 0)", rig.pc.screens[-1])

    def test_ge_follows_the_query_reply(self):
        rig = GatewayRig(query=True)
        rig.pc.query_reply = CM_QUERY_REPLY            # GE yes, CP310
        rig.bring_up()
        rig.logon("LOGON APPLID(SSH) DATA(user@devbox)")
        rig.advance(1.0)
        self.assertTrue(rig.app.use_ge)
        rig.output("╭─╮".encode())
        rig.pc.press(0x6E)                             # PA2: show it
        rig.pump()
        rig.advance(1.0)
        self.assertEqual(rig.pc.buffer.line(0)[:3], "┌─┐")
        off = GatewayRig(term=TermConfig(ge="off"), query=True)
        off.pc.query_reply = CM_QUERY_REPLY
        off.bring_up()
        off.logon("LOGON APPLID(SSH) DATA(user@devbox)")
        off.advance(1.0)
        self.assertFalse(off.app.use_ge)
        plain = self.connect()                         # no query: no GE
        self.assertFalse(plain.app.use_ge)

    def test_query_then_gateway(self):
        rig = GatewayRig(query=True)
        rig.bring_up()
        rig.logon("LOGON APPLID(SSH) DATA(user@devbox)")
        rig.advance(1.0)
        self.assertIn("WSF", rig.pc.requests)
        self.assertEqual(len(rig.procs), 1)
        self.assertIn("===>", rig.pc.screens[-1])
        self.assertEqual(rig.pc.violations, [])


def _reply_with_alternate(rows, cols):
    """SAMPLE_QUERY_REPLY (43x80 alternate) with another alternate size."""
    a6 = _qr(0xA6, "0000 0b01 00 0050 0018 %04x %04x".replace(" ", "")
             % (cols, rows))
    old = _qr(0xA6, "0000 0b01 00 0050 0018 0050 002b".replace(" ", ""))
    assert old in SAMPLE_QUERY_REPLY
    return SAMPLE_QUERY_REPLY.replace(old, a6)


class ScreenSizeTests(unittest.TestCase):
    """--screen: bigger 3270 screens (PCOMM's 32x80, 43x80, 27x132 ...)."""

    def connect(self, alt, reply=None, **cfg):
        rig = GatewayRig(**cfg)
        rig.pc.buffer = ds3270.ScreenBuffer(alt=alt)   # the PC's terminal
        if reply is not None:
            rig.pc.query_reply = reply
        rig.bring_up()
        rig.logon("LOGON APPLID(SSH) DATA(user@devbox)")
        rig.advance(1.0)
        return rig

    def test_bind_screen_size_bytes(self):
        ps = sna.build_bind("SSH", ext_ds=True, query_size=True)[14:26]
        self.assertEqual(ps.hex(), "028000000000000000000300")
        ps = sna.build_bind("SSH", 27, 132)[14:26]
        self.assertEqual(ps.hex(), "02000000000018501b847f00")
        ps = sna.build_bind("SSH")[14:26]
        self.assertEqual(ps.hex(), "020000000000185000007e00")

    def test_14_bit_addresses_past_4095(self):
        for a in (0, 1919, 4095, 4096, 9919, 0x3FFF):
            self.assertEqual(ds3270.dec_addr(ds3270.enc_addr(a)), a)
        self.assertEqual(ds3270.enc_addr(9919), bytes([0x26, 0xBF]))

    def test_auto_uses_the_alternate_size(self):
        rig = self.connect((43, 80), screen="auto")
        self.assertEqual(rig.pc.bind_rus[-1][24], 0x03)
        self.assertIn("WSF", rig.pc.requests)          # auto implies query
        self.assertEqual(rig.procs[0].size, (41, 80))  # ssh's window
        self.assertEqual((rig.pc.buffer.rows, rig.pc.buffer.cols), (43, 80))
        self.assertTrue(rig.pc.buffer.line(42).startswith(" ===>"))
        self.assertIn("PF1=More", rig.pc.buffer.line(41))
        rig.pc.type_enter("ls", field_addr=42 * 80 + 6)
        rig.pump()
        rig.advance(0.2)
        self.assertEqual(rig.procs[0].written[:2], [b"ls", b"\r"])
        rig.output(b"\x1b[41;1Hbottom")
        rig.pc.press(0x6E)                             # PA2: show it
        rig.pump()
        rig.advance(1.0)
        self.assertEqual(rig.pc.buffer.line(40).rstrip(), "bottom")
        self.assertEqual(rig.pc.buffer.rows, 43)       # still alternate
        self.assertEqual(rig.pc.violations, [])

    def test_auto_132_columns(self):
        rig = self.connect((27, 132), _reply_with_alternate(27, 132),
                           screen="auto")
        self.assertEqual(rig.procs[0].size, (25, 132))
        self.assertTrue(rig.pc.buffer.line(26).startswith(" ===>"))

    def test_auto_62x160_uses_14_bit_addresses(self):
        rig = self.connect((62, 160), _reply_with_alternate(62, 160),
                           screen="auto")
        self.assertEqual(rig.procs[0].size, (60, 160))
        self.assertTrue(rig.pc.buffer.line(61).startswith(" ===>"))
        rig.pc.type_enter("pwd", field_addr=61 * 160 + 6)
        rig.pump()
        rig.advance(0.2)
        self.assertEqual(rig.procs[0].written[:2], [b"pwd", b"\r"])

    def test_auto_on_a_24x80_terminal_stays_24x80(self):
        rig = self.connect((24, 80), CM_QUERY_REPLY, screen="auto")
        self.assertEqual(rig.procs[0].size, (22, 80))
        self.assertEqual(rig.pc.buffer.rows, 24)
        self.assertTrue(rig.pc.buffer.line(23).startswith(" ===>"))

    def test_auto_bind_refused_falls_back_to_24x80(self):
        rig = GatewayRig(screen="auto")

        def policy(daf, oaf, odai):
            ru = rig.pc.bind_rus[-1]
            return 0x08210000 if ru[24] == 0x03 else None
        rig.pc.bind_policy = policy
        rig.bring_up()
        rig.logon("LOGON APPLID(SSH) DATA(user@devbox)")
        rig.advance(1.0)
        self.assertEqual([ru[24] for ru in rig.pc.bind_rus], [0x03, 0x7E])
        self.assertEqual(rig.procs[0].size, (22, 80))

    def test_fixed_size_without_query(self):
        rig = self.connect((27, 132), screen="27x132")
        self.assertEqual(rig.pc.bind_rus[-1][24], 0x7F)
        self.assertNotIn("WSF", rig.pc.requests)
        self.assertEqual(rig.procs[0].size, (25, 132))
        self.assertEqual((rig.pc.buffer.rows, rig.pc.buffer.cols), (27, 132))

    def test_default_is_unchanged(self):
        rig = self.connect((43, 80), query=True)      # PC could do 43x80
        self.assertEqual(rig.pc.bind_rus[-1][24], 0x7E)
        self.assertEqual(rig.procs[0].size, (22, 80))
        self.assertEqual(rig.pc.buffer.rows, 24)

    def test_screen_arg(self):
        from snahost.__main__ import _screen_arg
        self.assertEqual(_screen_arg("AUTO"), "auto")
        self.assertEqual(_screen_arg("43X80"), "43x80")
        for bad in ("12x40", "big", "200x200"):
            with self.assertRaises(Exception):
                _screen_arg(bad)


    def test_tn3270_bind_by_interface_name(self):
        from snahost.__main__ import resolve_bind
        self.assertEqual(resolve_bind("10.100.1.5"), "10.100.1.5")
        self.assertEqual(resolve_bind("0.0.0.0"), "0.0.0.0")
        self.assertEqual(resolve_bind("en6", run=lambda argv: "10.0.0.9\n"),
                         "10.0.0.9")
        with self.assertRaises(OSError):
            resolve_bind("en9", run=lambda argv: "")

    def test_address_hint(self):
        from snahost.__main__ import address_hint
        own = bytes.fromhex("020000001234")
        hint = address_hint(None, None, own)
        self.assertIn("020000001234", hint[0])
        self.assertIn("--cm-address", hint[1])
        self.assertIsNone(address_hint("4000ECA20080", None, own))
        self.assertIsNone(address_hint(None, "02:00:37:45:00:01", own))


class RealPtyTests(unittest.TestCase):
    """One run through a real pseudo-terminal and /bin/sh."""

    def _group_left(self, pgid):
        out = os.popen("ps -A -o pgid=,pid=").read().split()
        return [int(p) for g, p in zip(out[::2], out[1::2])
                if int(g) == pgid]

    def test_close_ends_the_whole_program(self):
        if os.geteuid() == 0:
            self.skipTest("run the tests as a normal user")
        from snahost.ptyproc import PtyProcess
        cases = [["sleep", "30"],                       # exits on SIGHUP
                 ["sh", "-c", "trap '' HUP; sleep 30"],  # ignores it
                 ["sh", "-c", "nohup sleep 30 >/dev/null 2>&1 & wait"]]
        for argv in cases:
            p = PtyProcess(argv, 22, 80)
            time.sleep(0.2)
            p.close(grace=0.3)
            self.assertIsNotNone(p.exit_status, argv)   # reaped: no zombie
            time.sleep(0.05)
            self.assertEqual(self._group_left(p.pid), [], argv)

    def test_shell_round_trip(self):
        if os.geteuid() == 0:
            self.skipTest("run the tests as a normal user")
        term = TermConfig(command=["/bin/sh", "-c",
                                   "stty size; printf 'name? '; read x; "
                                   "printf '\\033[33mhi %s\\033[m\\n' \"$x\"; "
                                   "sleep 0.3"])
        term.spawn = None
        rig = GatewayRig(term=term)
        rig.host.cfg.term.spawn = None
        rig.bring_up()
        rig.logon("LOGON APPLID(SSH)")

        def run(seconds, until=None):
            """Pump for `seconds`, or until `until()` (then a little more)
            within a generous limit, so a busy machine doesn't fail it."""
            end = time.monotonic() + (10.0 if until else seconds)
            while time.monotonic() < end:
                if until is not None and until():
                    until, end = None, time.monotonic() + seconds
                fds = list(rig.host.watched)
                r = select.select(fds, [], [], 0.02)[0] if fds else []
                for fd in r:
                    rig.host.on_fd(fd)
                rig.advance(0.1)

        run(0.3, lambda: "name?" in rig.pc.screens[-1])
        self.assertIn("22 80", rig.pc.screens[-1])
        self.assertIn("name?", rig.pc.screens[-1])
        rig.enter("3270")
        run(0.3, lambda: rig.app.state == "ENDED")
        rig.pc.press(0x6E)                     # PA2: show what came since
        rig.pump()
        run(0.5)
        screen = rig.pc.screens[-1]
        self.assertIn("hi 3270", screen)
        row = screen.split("\n").index(
            next(x for x in screen.split("\n") if "hi 3270" in x))
        self.assertEqual(rig.pc.buffer.color_at(row, 0), termapp.YELLOW)
        self.assertIn("Session ended (exit 0)", screen)
        self.assertEqual(rig.pc.violations, [])


if __name__ == "__main__":
    unittest.main()
