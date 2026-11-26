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
from test_loopback import CM_QUERY_REPLY, Rig               # noqa: E402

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
        self.assertEqual(rig.procs[0].argv, ["ssh", "user@devbox"])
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
        self.assertEqual(rig.procs[0].argv, ["ssh", "someone@devbox.local"])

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

        def run(seconds):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                fds = list(rig.host.watched)
                r = select.select(fds, [], [], 0.02)[0] if fds else []
                for fd in r:
                    rig.host.on_fd(fd)
                rig.advance(0.1)

        run(1.0)
        self.assertIn("22 80", rig.pc.screens[-1])
        self.assertIn("name?", rig.pc.screens[-1])
        rig.enter("3270")
        run(1.5)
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
