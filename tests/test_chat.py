# SPDX-License-Identifier: GPL-3.0-or-later
"""The CHAT application: the room, a simulated PS/2 over SNA (live with
the keyboard locked, Attn to type) and TN3270 emulators (always free to
type).  Run:  python3 -m unittest -v"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from snahost import sna, tn3270                                # noqa: E402
from snahost.chatapp import (ChatApp, ChatRoom, clean_name,    # noqa: E402
                             wrap)
from snahost.host import Config, Host                         # noqa: E402
from snahost.sna import PIU, RH, TH                           # noqa: E402
from snahost.tn3270 import (DO, IAC, OPT_BINARY, OPT_EOR,      # noqa: E402
                            OPT_TTYPE, SB, SE, WILL)
from test_loopback import Rig                                 # noqa: E402
from test_tn3270 import Client                                # noqa: E402

INPUT = 23 * 80 + 6


class Someone:
    """Another member of the room, without a terminal."""

    def __init__(self, room, name):
        self.name, self.room = name, room
        self.port = type("Port", (), {"name": "TN9"})()
        room.members.append(self)


class RoomTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(clean_name("  Alice the great"), "Alice")
        self.assertEqual(clean_name("a.b!c"), "abc")
        self.assertEqual(clean_name("x" * 30), "x" * 12)
        self.assertEqual(clean_name(""), "")

    def test_unique(self):
        room = ChatRoom()
        Someone(room, "ALICE")
        me = Someone(room, "")
        self.assertEqual(room.unique("alice", me), "alice2")
        self.assertEqual(room.unique("BOB", me), "BOB")

    def test_wrap(self):
        self.assertEqual(wrap("one two three", 7, 5), ["one two", "three"])
        self.assertEqual(wrap("abcdefghij", 4, 4), ["abcd", "efgh", "ij"])
        self.assertEqual(wrap("", 5, 5), [""])

    def test_memory_only_and_capped(self):
        room = ChatRoom(keep=3)
        a = Someone(room, "A")
        for i in range(5):
            room.say(a, "m%d" % i)
        self.assertEqual([m.text for m in room.messages], ["m2", "m3", "m4"])


class SnaTests(unittest.TestCase):
    def connect(self, logon="LOGON APPLID(CHAT) DATA(ALICE)", room=None):
        self.room = room or ChatRoom()
        rig = Rig(Config(chat=self.room, uss=True))
        rig.bring_up()
        self.assertIn("LOGON APPLID(CHAT)", rig.pc.screens[-1])
        rig.pc.snf += 1
        rig.pc.link.send_data(PIU(TH(daf=0x00, oaf=0x02, snf=rig.pc.snf),
                                  RH(cat=sna.CAT_FMD, dr1=True),
                                  logon.encode("cp037")).encode())
        rig.pump()
        rig.advance(0.5)
        return rig

    @staticmethod
    def app(rig):
        return next(iter(rig.host.pus.values())).lus[2].app

    @staticmethod
    def attn(rig):
        rig.pc.snf += 1
        daf, oaf, odai = rig.pc.lulu
        rig.pc.link.send_data(PIU(
            TH(daf=oaf, oaf=daf, snf=rig.pc.snf, efi=True),
            RH(cat=sna.CAT_DFC, fi=True, dr1=True),
            bytes([0xC9, 0x00, 0x01, 0x00, 0x00])).encode())
        rig.pump()

    def test_live_then_attn_to_type(self):
        rig = self.connect()
        self.assertIsInstance(self.app(rig), ChatApp)
        screen = rig.pc.screens[-1]
        self.assertIn("SNAHOST CHAT", screen)
        self.assertIn("ALICE joined", screen)
        self.assertIn("LIVE", screen)
        self.assertTrue(rig.pc.host_may_send)      # snahost keeps the direction
        # someone else talks: it appears without a key
        bob = Someone(self.room, "BOB")
        self.room.say(bob, "hello from the 55SX")
        rig.advance(0.5)
        self.assertIn("BOB: hello from the 55SX", rig.pc.screens[-1])
        self.assertTrue(rig.pc.host_may_send)
        # Attn: the keyboard is handed over
        self.attn(rig)
        self.assertFalse(rig.pc.host_may_send)
        self.assertIn("ENTER sends", rig.pc.screens[-1])
        rig.pc.type_enter("hi bob", field_addr=INPUT)
        rig.pump()
        self.assertIn("ALICE: hi bob", rig.pc.screens[-1])
        self.assertEqual(self.room.messages[-1].text, "hi bob")
        self.assertTrue(rig.pc.host_may_send)      # live again
        self.assertEqual(rig.pc.violations, [])

    def test_commands_and_leaving(self):
        rig = self.connect()
        self.attn(rig)
        rig.pc.type_enter("/me waves", field_addr=INPUT)
        rig.pump()
        self.assertIn("* ALICE waves", rig.pc.screens[-1])
        self.attn(rig)
        rig.pc.type_enter("/nick Al", field_addr=INPUT)
        rig.pump()
        self.assertIn("ALICE is now Al", rig.pc.screens[-1])
        self.attn(rig)
        rig.pc.type_enter("/who", field_addr=INPUT)
        rig.pump()
        self.assertIn("Here: Al", rig.pc.screens[-1])
        rig.advance(9.0)                           # the message goes away
        self.assertIn("LIVE", rig.pc.screens[-1])
        self.attn(rig)
        rig.pc.press(0xF3)                         # PF3: leave
        rig.pump()
        self.assertIn("UNBIND", rig.pc.requests)
        self.assertEqual(self.room.messages[-1].text, "Al left")
        self.assertEqual(self.room.members, [])
        self.assertEqual(rig.pc.violations, [])

    def test_asks_for_a_name(self):
        rig = self.connect("LOGON APPLID(CHAT)")
        self.assertIn("Type a name for the chat", rig.pc.screens[-1])
        self.assertFalse(rig.pc.host_may_send)     # keyboard to the PS/2
        rig.pc.type_enter("bob", field_addr=INPUT)
        rig.pump()
        self.assertIn("bob joined", rig.pc.screens[-1])
        self.assertTrue(rig.pc.host_may_send)
        self.assertEqual(rig.pc.violations, [])

    def test_enter_alone_keeps_the_terminal_name(self):
        rig = self.connect("LOGON APPLID(CHAT)")
        rig.pc.type_enter("", field_addr=INPUT)
        rig.pump()
        self.assertIn("LU02 joined", rig.pc.screens[-1])

    def test_looking_back(self):
        room = ChatRoom()
        bob = Someone(room, "BOB")
        for i in range(40):
            room.say(bob, "message %d" % i)
        rig = self.connect(room=room)
        self.assertIn("message 39", rig.pc.screens[-1])
        self.attn(rig)
        rig.pc.press(0xF7)                         # PF7: back a page
        rig.pump()
        screen = rig.pc.screens[-1]
        self.assertNotIn("message 39", screen)
        self.assertIn("Looking back", screen)
        rig.pc.type_enter("", field_addr=INPUT)    # ENTER: the newest, live
        rig.pump()
        self.assertIn("ALICE joined", rig.pc.screens[-1])
        self.assertTrue(rig.pc.host_may_send)
        self.assertEqual(rig.pc.violations, [])


class TnTests(unittest.TestCase):
    def setUp(self):
        self.room = ChatRoom()
        self.cfg = Config(chat=self.room)
        self.host = Host(bytes(6), lambda raw: None, time.monotonic,
                         self.cfg, observed=True)
        self.server = tn3270.TnServer(self.host, "127.0.0.1", 0)
        self.addCleanup(self.server.close)

    def logged_on(self):
        c = Client(self.host, self.server.port)
        self.addCleanup(c.close)
        c.sock.sendall(bytes([IAC, WILL, OPT_TTYPE]))
        c.pump()
        c.sock.sendall(bytes([IAC, SB, OPT_TTYPE, 0]) + b"IBM-3278-2"
                       + bytes([IAC, SE]))
        c.pump()
        c.sock.sendall(bytes([IAC, WILL, OPT_EOR, IAC, DO, OPT_EOR,
                              IAC, WILL, OPT_BINARY, IAC, DO, OPT_BINARY]))
        c.pump()
        return c

    def test_two_emulators_talk(self):
        a = self.logged_on()
        b = self.logged_on()
        a.enter("LOGON APPLID(CHAT) DATA(ALICE)")
        b.enter("LOGON APPLID(CHAT) DATA(alice)")
        self.assertIn("alice was taken: you're alice2", b.screen().text())
        a.pump(0.3)
        self.assertIn("alice2 joined", a.screen().text())
        self.assertIn("2 here: ALICE, alice2", a.screen().text())
        n = len(b.records)
        a.enter("hello", addr=INPUT)
        b.pump(0.3)
        self.assertIn("ALICE: hello", b.screen().text())   # no key needed
        wcc = b.records[-1][1]
        self.assertTrue(wcc & 0x02)                # keyboard restored
        self.assertFalse(wcc & 0x01)               # what b is typing is kept
        self.assertGreater(len(b.records), n)
        a.press(0xF3)                              # PF3: leave
        b.pump(0.3)
        self.assertIn("ALICE left", b.screen().text())
        self.assertIn("1 here: alice2", b.screen().text())


if __name__ == "__main__":
    unittest.main()
