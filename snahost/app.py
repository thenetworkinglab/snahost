# SPDX-License-Identifier: GPL-3.0-or-later
"""The 'application' the fake host binds the terminal to: a tiny
line-oriented command screen.  Each instance serves one LU-LU session."""
from __future__ import annotations

import datetime
from typing import Callable, Dict, List, Optional, Tuple

from .ds3270 import Inbound, Screen

BANNER = [
    r"  ____  _   _    _    _   _  ___  ____ _____ ",
    r" / ___|| \ | |  / \  | | | |/ _ \/ ___|_   _|",
    r" \___ \|  \| | / _ \ | |_| | | | \___ \ | |  ",
    r"  ___) | |\  |/ ___ \|  _  | |_| |___) || |  ",
    r" |____/|_| \_/_/   \_\_| |_|\___/|____/ |_|  ",
]

HELP = [
    "Commands:  HELP   TIME   WHO   ECHO <text>   CLEAR   LOGOFF",
    "Keys:      ENTER runs a command, PF3 logs off, CLEAR redraws.",
]


class DemoApp:
    MAX_LINES = 9

    def __init__(self, applid: str, info: Callable[[], Dict[str, str]]):
        self.applid = applid.upper()
        self.info = info
        self.lines: List[str] = []

    def _screen(self) -> bytes:
        s = Screen()
        where = self.info().get("host MAC", "?")
        s.text(0, 0, " %-8s  fake SNA host at %s" % (self.applid, where), high=True)
        s.text(0, 61, datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
        for i, line in enumerate(BANNER):
            s.text(2 + i, 16, line, high=True)
        for i, line in enumerate(self.lines[-self.MAX_LINES:]):
            s.text(9 + i, 1, line[:78])
        s.text(20, 1, "===>", high=True)
        s.input(20, 6, 70)
        s.text(22, 1, "PF3=Logoff  ENTER=Run  Type HELP for commands")
        return s.encode()

    def start(self) -> bytes:
        i = self.info()
        self.lines = ["Session bound: LU %s at PU %s" % (
            i.get("locaddr", "?"), i.get("pu", "?"))]
        if "3270" in i:
            self.lines.append("Terminal: " + i["3270"])
        self.lines += [""] + HELP
        return self._screen()

    def handle(self, inb: Inbound) -> Tuple[Optional[bytes], bool]:
        """Returns (outbound stream or None, logoff?)."""
        if inb.aid_name == "PF3":
            return None, True
        if inb.aid_name == "CLEAR":
            return self._screen(), False
        if inb.aid_name != "ENTER":
            self.lines.append("(%s pressed)" % inb.aid_name)
            return self._screen(), False

        cmd = inb.text()
        word = cmd.split(" ", 1)[0].upper() if cmd else ""
        rest = cmd[len(word):].strip()
        self.lines.append("> " + cmd)
        if not word:
            pass
        elif word == "HELP":
            self.lines += HELP
        elif word == "TIME":
            self.lines.append(datetime.datetime.now().strftime(
                "It is %H:%M:%S on %A %d %B %Y."))
        elif word == "ECHO":
            self.lines.append(rest)
        elif word == "WHO":
            for k, v in self.info().items():
                self.lines.append("  %-10s %s" % (k, v))
        elif word == "CLEAR":
            self.lines = []
        elif word in ("LOGOFF", "BYE", "EXIT", "QUIT"):
            return None, True
        else:
            self.lines.append("Unknown command %s. Type HELP." % word)
        return self._screen(), False
