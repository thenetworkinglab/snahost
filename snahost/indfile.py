# SPDX-License-Identifier: GPL-3.0-or-later
"""The host side of IBM 3270 file transfer (IND$FILE), CUT mode.

CM's SEND and RECEIVE commands type an IND$FILE command, as at a TSO
READY prompt, and press ENTER.  The host then talks to CM through the
screen.  Every host write is a "frame": a skip field attribute at the
last position (1919) and, from position 0, a frame type, a sequence
byte and the frame's contents.  CM answers each frame with ENTER.

    host                                   CM (RECEIVE, i.e. a GET)
    control frame 8181 (command accepted)  -> ENTER
    data frame, data frame, ...            -> ENTER after each
    data frame holding only 5C A9 (EOF)    -> ENTER
    control frame 8189 (complete)          -> ENTER, "transfer complete"

An abort is a control frame 8194 (file error) or 8198 (transmission
error) with an 80-character message from position 4.

File bytes travel in a printable form: four "quadrants", each mapping 77
byte values onto 77 printable characters.  A selector character switches
quadrant, and the quadrant stays in force until the next selector.

The frame layout, the tables and the checksum follow x3270's client-side
implementation (Common/ft_cut.c and include/ft_cut_ds.h by Paul Mattes),
the reference for what IBM's IND$FILE sends.  Only GET (the PC receiving)
is implemented so far.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import ds3270
from .ds3270 import SBA, SF, enc_addr, enc_attr

log = logging.getLogger("snahost")

EBCDIC = ds3270.EBCDIC
O_SF = 1919                       # the CUT field attribute (24x80)
O_RESPONSE = O_SF - 5             # where the PC writes an abort's reason
O_DT_DATA = 5
MAX_DATA = 1900                   # encoded bytes per data frame (as the
                                  # MVS IND$FILE; x3270 takes up to 1909)

FT_DATA, FT_DATA_REQUEST, FT_CONTROL_CODE = 0xC1, 0xC2, 0xC3
SC_HOST_ACK, SC_XFER_COMPLETE = 0x8181, 0x8189
SC_ABORT_FILE, SC_ABORT_XMIT = 0x8194, 0x8198
EOF_DATA = bytes([0x5C, 0xA9])
XLATE_NULL = 0xC1

ALPHAS = (" ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
          "0123456789%&_()<+,-./:>?")
TABLE6 = "abcdefghijklmnopqrstuvwxyz&-.,:+ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
assert len(ALPHAS) == 77 and len(TABLE6) == 64

# (selector, the 77 byte values its elements stand for), from ft_cut.c
QUADRANTS: List[Tuple[int, bytes]] = [
    (0x5E, bytes([
        0x40, 0xc1, 0xc2, 0xc3, 0xc4, 0xc5, 0xc6, 0xc7, 0xc8, 0xc9, 0xd1,
        0xd2, 0xd3, 0xd4, 0xd5, 0xd6, 0xd7, 0xd8, 0xd9, 0xe2, 0xe3, 0xe4,
        0xe5, 0xe6, 0xe7, 0xe8, 0xe9, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86,
        0x87, 0x88, 0x89, 0x91, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98,
        0x99, 0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa8, 0xa9, 0xf0, 0xf1,
        0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7, 0xf8, 0xf9, 0x6c, 0x50, 0x6d,
        0x4d, 0x5d, 0x4c, 0x4e, 0x6b, 0x60, 0x4b, 0x61, 0x7a, 0x6e, 0x6f])),
    (0x7E, bytes([
        0x20, 0x41, 0x42, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49, 0x4a,
        0x4b, 0x4c, 0x4d, 0x4e, 0x4f, 0x50, 0x51, 0x52, 0x53, 0x54, 0x55,
        0x56, 0x57, 0x58, 0x59, 0x5a, 0x61, 0x62, 0x63, 0x64, 0x65, 0x66,
        0x67, 0x68, 0x69, 0x6a, 0x6b, 0x6c, 0x6d, 0x6e, 0x6f, 0x70, 0x71,
        0x72, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7a, 0x30, 0x31,
        0x32, 0x33, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x25, 0x26, 0x27,
        0x28, 0x29, 0x2a, 0x2b, 0x2c, 0x2d, 0x2e, 0x2f, 0x3a, 0x3b, 0x3f])),
    (0x5C, bytes([
        0x00, 0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09,
        0x0a, 0x0b, 0x0c, 0x0d, 0x0e, 0x0f, 0x10, 0x11, 0x12, 0x13, 0x14,
        0x15, 0x16, 0x17, 0x18, 0x19, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x3c, 0x3d,
        0x3e, 0x00, 0xfa, 0xfb, 0xfc, 0xfd, 0xfe, 0xff, 0x7b, 0x7c, 0x7d,
        0x7e, 0x7f, 0x1a, 0x1b, 0x1c, 0x1d, 0x1e, 0x1f, 0x00, 0x00, 0x00])),
    (0x7D, bytes([
        0x00, 0xa0, 0xa1, 0xea, 0xeb, 0xec, 0xed, 0xee, 0xef, 0xe0, 0xe1,
        0xaa, 0xab, 0xac, 0xad, 0xae, 0xaf, 0xb0, 0xb1, 0xb2, 0xb3, 0xb4,
        0xb5, 0xb6, 0xb7, 0xb8, 0xb9, 0x80, 0x00, 0xca, 0xcb, 0xcc, 0xcd,
        0xce, 0xcf, 0xc0, 0x00, 0x8a, 0x8b, 0x8c, 0x8d, 0x8e, 0x8f, 0x90,
        0x00, 0xda, 0xdb, 0xdc, 0xdd, 0xde, 0xdf, 0xd0, 0x00, 0x00, 0x21,
        0x22, 0x23, 0x24, 0x5b, 0x5c, 0x00, 0x5e, 0x5f, 0x00, 0x9c, 0x9d,
        0x9e, 0x9f, 0xba, 0xbb, 0xbc, 0xbd, 0xbe, 0xbf, 0x9a, 0x9b, 0x00])),
]
OTHER_2 = 2                       # the quadrant where 00 entries are real
ELEMENT = [ord(c.encode(EBCDIC)) for c in ALPHAS]   # index -> screen byte

# byte value -> [(quadrant, element index)], first match per quadrant
_WHERE = {}
for _q, (_sel, _tab) in enumerate(QUADRANTS):
    for _ix, _b in enumerate(_tab):
        if _b == 0:
            continue                                  # a hole
        _WHERE.setdefault(_b, {}).setdefault(_q, _ix)
assert len(_WHERE) == 255                             # every byte but 00


def to6(n: int) -> int:
    """A 6-bit value as the screen byte CM reads it from."""
    return ord(TABLE6[n & 0x3F].encode(EBCDIC))


class Encoder:
    """File bytes to CUT data characters; the quadrant carries over
    between frames, as CM's decoder expects."""

    def __init__(self):
        self.quadrant = -1

    def encode_byte(self, b: int) -> bytes:
        if b == 0:
            if self.quadrant == OTHER_2:
                return bytes([XLATE_NULL])
            self.quadrant = OTHER_2
            return bytes([QUADRANTS[OTHER_2][0], XLATE_NULL])
        where = _WHERE[b]
        if self.quadrant in where:
            return bytes([ELEMENT[where[self.quadrant]]])
        q = min(where)
        self.quadrant = q
        return bytes([QUADRANTS[q][0], ELEMENT[where[q]]])

    def frames(self, data: bytes, size: int = MAX_DATA) -> List[bytes]:
        """The data cut into frame-sized pieces of encoded characters,
        never splitting a selector from its element."""
        out, cur = [], bytearray()
        for b in data:
            e = self.encode_byte(b)
            if len(cur) + len(e) > size:
                out.append(bytes(cur))
                cur = bytearray()
            cur += e
        if cur:
            out.append(bytes(cur))
        return out


def checksum(encoded: bytes) -> int:
    cs = 0
    for b in encoded:
        cs ^= b
    return to6(cs)


def frame_stream(frame: bytes, erase: bool = True, pad: int = 0) -> bytes:
    """A 3270 Erase/Write (or Write) holding one CUT frame, laid out as
    real hosts do (the VM/370 trace in x3270's tests, and the MVS 3.8
    IND$FILE): the frame from position 0; at 1914 an unprotected field
    with MDT on and the cursor in it, four nulls long, where the PC puts
    an abort's reason; at 1919 a protected numeric (skip) non-display
    attribute, whose field wraps round and hides the frame.  IBM's CM
    ignores a frame without the response field and cursor."""
    cmd = ds3270.CMD_ERASE_WRITE if erase else ds3270.CMD_WRITE
    return (bytes([cmd, 0xC2])                        # restore keyboard
            + bytes([SBA]) + enc_addr(O_SF)
            + bytes([SBA]) + enc_addr(0) + frame
            + bytes(max(0, pad - len(frame)))         # VM/370 pads to 100
            + bytes([SBA]) + enc_addr(O_RESPONSE)
            + bytes([SF, enc_attr(ds3270.A_MDT)])     # X'C1'
            + bytes([ds3270.IC]) + bytes(4)
            + bytes([SF, enc_attr(ds3270.A_PROT | ds3270.A_NUM
                                  | ds3270.A_NODISP)]))   # X'7C' at 1919


def control_frame(seq: int, code: int, message: str = " ") -> bytes:
    """The host's control frame.  The ack carries one blank; the others a
    TRANSnn message ending in '$', blank-padded to 69 like the MVS
    IND$FILE (CM shows it)."""
    if code != SC_HOST_ACK:
        message = message[:69].ljust(69)
    return (bytes([FT_CONTROL_CODE, to6(seq), code >> 8, code & 0xFF])
            + message.encode(EBCDIC, "replace"))


def data_frame(seq: int, encoded: bytes) -> bytes:
    n = len(encoded)
    return (bytes([FT_DATA, to6(seq), checksum(encoded), to6(n >> 6),
                   to6(n)]) + encoded)


# -- the IND$FILE command -------------------------------------------------
@dataclass
class Command:
    direction: str                 # GET (host -> PC) or PUT
    name: str                      # as typed, quotes removed
    options: Set[str] = field(default_factory=set)

    @property
    def binary(self) -> bool:
        return "ASCII" not in self.options

    @property
    def crlf(self) -> bool:
        return "CRLF" in self.options

    def paths(self) -> List[str]:
        """Where to look: TSO style uppercases everything, so the lower
        case form first, then the name as it came."""
        names = [self.name.lower(), self.name]
        return list(dict.fromkeys(names))


_CMD_RE = re.compile(r"^\s*IND\$FILE\s+(GET|PUT)\s+('[^']*'|\S+)(.*)$", re.I)


def parse_command(text: str) -> Optional[Command]:
    m = _CMD_RE.match(text)
    if not m:
        return None
    name = m.group(2).strip("'")
    opts = set(re.findall(r"[A-Z0-9]+", m.group(3).upper()))
    return Command(m.group(1).upper(), name, opts)


PC_CODEPAGE = "cp437"      # what OS/2 CM sends and expects for ASCII


def text_for_pc(data: bytes, crlf: bool) -> bytes:
    """ASCII transfers to the PC.  The host does the translating (CM's
    SEND/RECEIVE: "Causes the host program to translate"), so the PC gets
    its own code page, and CR LF line ends only with CRLF."""
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    if crlf:
        text = text.replace("\n", "\r\n")
    return text.encode(PC_CODEPAGE, "replace")


# -- fetching the file ----------------------------------------------------
CONTROL_PATH = "~/.ssh/snahost-%C"   # shared with the gateway's own ssh
MAX_FILE = 16 * 1024 * 1024


def fetch_argv(dest: Optional[str], paths: List[str]) -> List[str]:
    """The command that prints the file on stdout: through the gateway's
    ssh connection when there is a destination, else locally."""
    def q(path: str) -> str:
        if path.startswith("~/"):
            return "~/" + _shquote(path[2:])
        return _shquote(path)
    script = " || ".join("cat -- %s 2>/dev/null" % q(p) for p in paths)
    if dest:
        return ["ssh", "-o", "ControlPath=" + CONTROL_PATH,
                "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                dest, script]
    return ["/bin/sh", "-c", script.replace("~/", "$HOME/")]


def store_argv(dest: Optional[str], path: str, append: bool) -> List[str]:
    """The command that writes stdin to the file (or appends to it)."""
    q = ("~/" + _shquote(path[2:])) if path.startswith("~/") \
        else _shquote(path)
    script = "cat %s %s" % (">>" if append else ">", q)
    if dest:
        return ["ssh", "-o", "ControlPath=" + CONTROL_PATH,
                "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                dest, script]
    return ["/bin/sh", "-c", script.replace("~/", "$HOME/")]


def text_from_pc(records: List[bytes], crlf: bool) -> bytes:
    """ASCII transfers from the PC: its code page to UTF-8; with CRLF the
    CR LF line ends become Unix ones and a DOS end-of-file ^Z goes."""
    text = b"".join(records).decode(PC_CODEPAGE, "replace")
    if crlf:
        text = text.rstrip("\x1a").replace("\r\n", "\n")
    return text.encode("utf-8")


def _shquote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


class Fetch:
    """Runs a command as the user in a thread: fetch_argv() with no input,
    or store_argv() with the file on stdin.  done/data/error."""

    def __init__(self, argv: List[str],
                 runner: Optional[Callable] = None,
                 input: Optional[bytes] = None):
        self.argv, self.input = argv, input
        self.done = False
        self.data: Optional[bytes] = None
        self.error = ""
        self._runner = runner or _run_as_user
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            rc, out, err = (self._runner(self.argv) if self.input is None
                            else self._runner(self.argv, self.input))
            if rc == 0 and len(out) <= MAX_FILE:
                self.data = out
            elif rc == 0:
                self.error = "file is larger than %d bytes" % MAX_FILE
            else:
                self.error = (err.decode("utf-8", "replace").strip()
                              or "not found or not readable")
        except Exception as e:                       # noqa: BLE001
            self.error = str(e)
        self.done = True


def _run_as_user(argv: List[str], input: Optional[bytes] = None
                 ) -> Tuple[int, bytes, bytes]:
    from .ptyproc import become, target_user, user_env
    user = target_user()
    p = subprocess.run(argv, input=input if input is not None else b"",
                       capture_output=True, env=user_env(user), timeout=120,
                       preexec_fn=lambda: become(user))
    return p.returncode, p.stdout, p.stderr


# -- one transfer -------------------------------------------------------
class Transfer:
    """Drives one IND$FILE exchange.  `send(stream)` writes a 3270 stream
    and hands CM the direction; on_query_reply() and on_key() take CM's
    answers.  `finished` is set once CM has acknowledged the last frame.

    Like the real hosts in x3270's traces, the first thing sent after the
    IND$FILE command is a Read Partition Query; the first CUT frame
    follows CM's Query Reply."""

    START_DELAY = 0.2     # before the query
    QUERY_WAIT = 5.0      # go on without a Query Reply after this
    NO_ANSWER = 10.0      # CM answers a frame within a fraction of a
                          # second; a key after this long is a person's
    PRE = ("START", "QUERY", "READY")      # nothing of the transfer sent

    def __init__(self, cmd: Command, dest: Optional[str],
                 send: Callable[[bytes], None], name: str = "",
                 runner: Optional[Callable] = None,
                 clock: Optional[Callable[[], float]] = None,
                 start_delay: Optional[float] = None, erase: bool = True,
                 pad: int = 0, query: bool = True):
        self.cmd, self.send, self.name = cmd, send, name
        import time
        self.clock = clock or time.monotonic
        self.started = self.sent_at = self.clock()
        self.start_delay = (self.START_DELAY if start_delay is None
                            else start_delay)
        self.erase, self.pad, self.query = erase, pad, query
        self.seq = 0
        self.frames: List[bytes] = []
        self.next = 0
        self.last: Optional[bytes] = None
        self.finished = False
        self.result = ""
        self.size = 0
        self.state = "START"
        self.fetch: Optional[Fetch] = None
        if cmd.direction == "GET":
            argv = fetch_argv(dest, cmd.paths())
            log.info("%s: IND$FILE GET %s: fetching (%s)", name, cmd.name,
                     " ".join(argv[:-1] + ["..."]))
            self.fetch = Fetch(argv, runner)

    @property
    def wants_query_reply(self) -> bool:
        return self.state == "QUERY"

    def progress(self) -> Dict[str, object]:
        """For the operator console.  GET is host to PC (CM's RECEIVE), PUT
        PC to host (SEND).  done/total are bytes on the wire; total is None
        while it isn't known (a SEND until the PC's end of file)."""
        chunks = getattr(self, "records", None) or self.frames
        if self.cmd.direction == "PUT":
            done, total = self.size, None
            if self.state not in ("P_OPEN", "P_GET") + self.PRE:
                total = self.size
        else:
            total = sum(len(c) for c in chunks) if chunks else None
            done = sum(len(c) for c in chunks[:self.next])
        return {"direction": self.cmd.direction, "name": self.cmd.name,
                "mode": "binary" if self.cmd.binary else "ascii",
                "state": self.state, "done": done, "total": total,
                "seconds": round(self.clock() - self.started, 1),
                "finished": self.finished, "result": self.result}

    def _write(self, frame: bytes) -> None:
        self.last = frame_stream(frame, self.erase, self.pad)
        self.seq += 1
        self.sent_at = self.clock()
        self.send(self.last)

    def unanswered(self) -> bool:
        """Something went out and CM hasn't answered for longer than its
        own timeout: it has given up, and the next key is a person's."""
        return (self.state not in ("START", "READY")
                and self.clock() - self.sent_at > self.NO_ANSWER)

    def _abort(self, code: int, message: str) -> None:
        log.warning("%s: IND$FILE aborted: %s", self.name, message)
        self.result = message
        self.state = "ABORT"
        self._write(control_frame(self.seq, code,
                                  "TRANS00%s$" % message[:61]))

    def on_query_reply(self, data: bytes) -> None:
        log.info("%s: IND$FILE: Query Reply from CM (%d bytes)", self.name,
                 len(data))
        if self.state == "QUERY":
            self.state = "READY"
            self.tick()

    def tick(self) -> None:
        if self._pre():
            self._ready()

    def _pre(self) -> bool:
        """The query step shared by both modes; True once READY."""
        now = self.clock()
        if self.state == "START":
            if now - self.started < self.start_delay:
                return
            if not self.query:
                self.state = "READY"
            else:
                log.info("%s: IND$FILE: sending Read Partition Query",
                         self.name)
                self.state = "QUERY"
                self.sent_at = now
                from .query import READ_PARTITION_QUERY
                self.send(READ_PARTITION_QUERY)
                return False
        if self.state == "QUERY" and now - self.sent_at > self.QUERY_WAIT:
            log.warning("%s: IND$FILE: no Query Reply; going on",
                        self.name)
            self.state = "READY"
        return self.state == "READY"

    def _ready(self) -> None:
        """CUT: the file is in hand (or not): start, or abort."""
        if self.fetch is None:
            self._abort(SC_ABORT_FILE, "snahost: SEND is not supported in CUT "
                        "mode; use DFT")
            return
        if not self.fetch.done:
            return
        if self.fetch.data is None:
            self._abort(SC_ABORT_FILE, "snahost: cannot read %s: %s"
                        % (self.cmd.paths()[0], self.fetch.error))
            return
        data = self.fetch.data
        if not self.cmd.binary:
            data = text_for_pc(data, self.cmd.crlf)
        self.size = len(self.fetch.data)
        self.frames = Encoder().frames(data)
        log.info("%s: IND$FILE GET %s: %d bytes in %d frames", self.name,
                 self.cmd.name, self.size, len(self.frames))
        self.state = "ACK"
        self._write(control_frame(self.seq, SC_HOST_ACK))

    def on_key(self, aid: str) -> None:
        """CM's reply to the last frame: ENTER = go on, PF1 = send it
        again, PF2 = CM gives up, CLEAR/PA2 = resynchronise (resend)."""
        if self.state in self.PRE:
            return                         # nothing of ours to answer
        if aid == "PF2":
            log.warning("%s: IND$FILE: the PC aborted the transfer",
                        self.name)
            self.result = self.result or "aborted by the PC"
            self.finished = True
            return
        if aid != "ENTER":
            log.info("%s: IND$FILE: %s from the PC, sending the frame "
                     "again", self.name, aid)
            if self.last is not None:
                self.send(self.last)
            return
        if self.state == "ABORT" or self.state == "DONE":
            self.finished = True
            return
        if self.next < len(self.frames):                # ACK or DATA
            self.state = "DATA"
            self._write(data_frame(self.seq, self.frames[self.next]))
            self.next += 1
        elif self.state != "EOF":
            self.state = "EOF"
            self._write(data_frame(self.seq, EOF_DATA))
        else:
            self.state = "DONE"
            self.result = "%d bytes sent" % self.size
            log.info("%s: IND$FILE GET %s: complete, %s", self.name,
                     self.cmd.name, self.result)
            self._write(control_frame(self.seq, SC_XFER_COMPLETE,
                                      "TRANS03File transfer complete$"))


# -- DFT mode: structured fields instead of screens ------------------------
# Layout from x3270's include/ft_dft_ds.h and the TSO host trace in its
# s3270/Test/ft_dft.trc.  The host opens "FT:DATA", inserts the file in
# records, closes, then opens "FT:MSG" and inserts the TRANS03 message.
DFT_PREFIX = bytes([0x00, 0x06, 0x40, 0x00, 0xF1, 0xC2])   # 3270DS: Write,
                                                           # WCC C2
DFT_OPEN, DFT_INSERT_REQ, DFT_DATA_INSERT = 0x0012, 0x4711, 0x4704
DFT_CLOSE = 0x4112
DFT_OPEN_ACK, DFT_INSERT_ACK, DFT_CLOSE_ACK = 0x0009, 0x4705, 0x4109
DFT_RECORD = 1024                 # bytes of file per Insert


def _sf(body: bytes) -> bytes:
    return (len(body) + 2).to_bytes(2, "big") + body


def dft_wsf(*bodies: bytes) -> bytes:
    """A Write Structured Field: the 3270DS field that unlocks the
    keyboard (so the PC can answer), then the transfer fields."""
    return bytes([0xF3]) + DFT_PREFIX + b"".join(_sf(b) for b in bodies)


def dft_open(name: str) -> bytes:
    """Open for host-to-PC data, as the TSO host opens FT:MSG."""
    return (bytes([0xD0, 0x00, 0x12, 0x01, 0x06, 0x01, 0x01, 0x04, 0x03,
                   0x0A, 0x0A, 0x00, 0x00, 0x00, 0x00, 0x11, 0x01, 0x01,
                   0x00, 0x50, 0x05, 0x52, 0x03, 0xF0, 0x03, 0x09])
            + name.encode("ascii"))


def dft_open_put(name: str) -> bytes:
    """Open for PC-to-host data, as the TSO host opens FT:DATA for a PUT
    (direction 0001, record size X'3FEF')."""
    return (bytes([0xD0, 0x00, 0x12, 0x01, 0x06, 0x01, 0x01, 0x04, 0x03,
                   0x0A, 0x0A, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x01,
                   0x00, 0x50, 0x05, 0x52, 0x03, 0xF0, 0x08, 0x06, 0x27,
                   0x04, 0x3F, 0xEF, 0x03, 0x09]) + name.encode("ascii"))


def dft_get() -> List[bytes]:
    """Set Cursor then Get: ask the PC for its next record."""
    return [bytes([0xD0, 0x45, 0x11, 0x01, 0x05, 0x00, 0x06, 0x00, 0x09,
                   0x05, 0x01, 0x03, 0x00]),
            bytes([0xD0, 0x46, 0x11, 0x01, 0x04, 0x00, 0x80])]


DFT_GET_REPLY, DFT_ERR_EOF = 0x4605, 0x2200


def dft_get_data(data: bytes) -> Optional[bytes]:
    """The record in the PC's Get reply: 88 len D0 46 05 63 06 rec(4)
    C0 80 61 len+5 data."""
    if len(data) < 17 or data[14] != 0x61:
        return None
    n = int.from_bytes(data[15:17], "big") - 5
    return data[17:17 + n]


def dft_insert(data: bytes) -> List[bytes]:
    return [bytes([0xD0, 0x47, 0x11, 0x01, 0x05, 0x00, 0x80, 0x00]),
            bytes([0xD0, 0x47, 0x04, 0xC0, 0x80, 0x61])
            + (len(data) + 5).to_bytes(2, "big") + data]


def dft_close() -> bytes:
    return bytes([0xD0, 0x41, 0x12])


def dft_reply(data: bytes) -> Optional[int]:
    """The type of the PC's answer (an inbound AID X'88' structured
    field D0 xx yy), or None if it isn't one."""
    if len(data) >= 6 and data[0] == 0x88 and data[3] == 0xD0:
        return int.from_bytes(data[4:6], "big")
    return None


class DftTransfer(Transfer):
    """IND$FILE GET in DFT mode: each step is a Write Structured Field
    that the PC answers with an inbound structured field."""

    MSG_CLOSE_MODES = ("nocd", "cd", "skip")

    def __init__(self, cmd: Command, dest: Optional[str], *a,
                 msg_close: str = "nocd", **k):
        super().__init__(cmd, dest, *a, **k)
        self.dest = dest
        # How the FT:MSG channel ends.  nocd: Close keeping the direction,
        # done at once (OS/2 1.3 CM never answers it); cd: Close passing
        # the direction, done when the PC answers; skip: no Close.
        self.msg_close = msg_close
        self.records: List[bytes] = []
        self.received: List[bytes] = []
        self.store: Optional[Fetch] = None
        self.runner = k.get("runner")

    @property
    def wants_query_reply(self) -> bool:
        return self.state == "QUERY"

    @property
    def wants_sf(self) -> bool:
        return self.state not in self.PRE

    def _send_wsf(self, *bodies: bytes, cd: bool = True) -> None:
        """cd=False: keep the direction (the gateway writes next)."""
        self.last = dft_wsf(*bodies)
        self.sent_at = self.clock()
        if cd:
            self.send(self.last)
        else:
            self.send(self.last, False)

    def _abort(self, code: int, message: str) -> None:
        log.warning("%s: IND$FILE aborted: %s", self.name, message)
        self.result = message
        self.message = "TRANS00 %s" % message[:70]
        self.state = "MSG_OPEN"
        self._send_wsf(dft_open("FT:MSG "))

    def tick(self) -> None:
        super().tick()
        if self.state == "P_STORE" and self.store.done:
            if self.store.error:
                self.result = "cannot write %s: %s" % (
                    self.target, self.store.error)
                log.warning("%s: IND$FILE PUT: %s", self.name, self.result)
                self.message = "TRANS00 snahost: %s" % self.result[:62]
            else:
                self.result = "%d bytes received" % self.size
                log.info("%s: IND$FILE PUT %s (DFT): stored as %s, %s",
                         self.name, self.cmd.name, self.target, self.result)
                self.message = "TRANS03 File transfer complete"
            self.state = "P_CLOSE"
            self._send_wsf(dft_close())

    def _ready(self) -> None:
        if self.cmd.direction == "PUT":
            self.target = self.cmd.paths()[0]
            log.info("%s: IND$FILE PUT %s (DFT): to %s", self.name,
                     self.cmd.name, self.target)
            self.state = "P_OPEN"
            self._send_wsf(dft_open_put("FT:DATA"))
            return
        if not self.fetch.done:
            return
        if self.fetch.data is None:
            return self._abort(0, "snahost: cannot read %s: %s"
                               % (self.cmd.paths()[0], self.fetch.error))
        data = self.fetch.data
        if not self.cmd.binary:
            data = text_for_pc(data, self.cmd.crlf)
        self.size = len(self.fetch.data)
        self.records = [data[i:i + DFT_RECORD]
                        for i in range(0, len(data), DFT_RECORD)]
        log.info("%s: IND$FILE GET %s (DFT): %d bytes in %d records",
                 self.name, self.cmd.name, self.size, len(self.records))
        self.state = "OPEN"
        self._send_wsf(dft_open("FT:DATA"))

    def on_sf(self, data: bytes) -> None:
        kind = dft_reply(data)
        log.info("%s: IND$FILE (DFT): reply %s in state %s", self.name,
                 "%04X" % kind if kind is not None else data[:8].hex(),
                 self.state)
        if self.state in ("P_OPEN", "P_GET"):
            return self._put_reply(kind, data)
        if kind is None or kind & 0xFF == 0x08:            # error reply
            self.result = self.result or "error reply from the PC: %s" \
                % data[:16].hex()
            log.warning("%s: IND$FILE (DFT): %s", self.name, self.result)
            self.finished = True
            return
        if self.state in ("OPEN", "DATA"):
            if self.next < len(self.records):
                self.state = "DATA"
                self._send_wsf(*dft_insert(self.records[self.next]))
                self.next += 1
            else:
                self.state = "CLOSE"
                self._send_wsf(dft_close())
        elif self.state == "CLOSE":
            self.result = "%d bytes sent" % self.size
            log.info("%s: IND$FILE GET %s (DFT): complete, %s", self.name,
                     self.cmd.name, self.result)
            self.message = "TRANS03 File transfer complete"
            self.state = "MSG_OPEN"
            self._send_wsf(dft_open("FT:MSG "))
        elif self.state == "MSG_OPEN":
            self.state = "MSG"
            # ASCII, as the TSO host in x3270's trace sends it ("TRANS"
            # = 54 52 41 4E 53); CM 1.3 shows an EBCDIC one as junk under
            # TRANS124 "message received from host"
            self._send_wsf(*dft_insert(self.message.encode("ascii",
                                                           "replace")))
        elif self.state == "MSG" and self.msg_close == "skip":
            self.state = "MSG_DONE"            # the PC's reply gave us the
            self.finished = True               # direction: redraw at once
        elif self.state == "MSG" and self.msg_close == "cd":
            self.state = "MSG_CLOSE"           # done when the PC answers
            self._send_wsf(dft_close())
        elif self.state == "MSG":
            # OS/2 1.3 CM never answers this last Close (x3270 does): its
            # transfer program has already ended.  Done once it is sent,
            # or the next SEND/RECEIVE would find this one still waiting.
            # Keep the direction, as TSO does to write READY: the gateway
            # redraws at once, clearing the command CM left in the field.
            self.state = "MSG_CLOSE"
            self._send_wsf(dft_close(), cd=False)
            self.finished = True
        elif self.state == "MSG_CLOSE":
            self.finished = True
        elif self.state == "P_CLOSE":
            self.state = "MSG_OPEN"
            self._send_wsf(dft_open("FT:MSG "))

    def _put_reply(self, kind: Optional[int], data: bytes) -> None:
        """SEND: after the Open, Get records until the PC says end of
        file, then store them."""
        if self.state == "P_OPEN" and kind == DFT_OPEN_ACK:
            self.state = "P_GET"
            self._send_wsf(*dft_get())
            return
        if self.state == "P_GET" and kind == DFT_GET_REPLY:
            rec = dft_get_data(data)
            if rec is not None:
                self.received.append(rec)
                self.size += len(rec)
                if self.size > MAX_FILE:
                    return self._put_failed("file is larger than %d bytes"
                                            % MAX_FILE)
                self._send_wsf(*dft_get())
                return
        if (self.state == "P_GET" and kind is not None and kind & 0xFF == 8
                and data.find(DFT_ERR_EOF.to_bytes(2, "big"), 6) >= 0):
            log.info("%s: IND$FILE PUT %s (DFT): end of file, %d bytes in "
                     "%d records", self.name, self.cmd.name, self.size,
                     len(self.received))
            body = (b"".join(self.received) if self.cmd.binary
                    else text_from_pc(self.received, self.cmd.crlf))
            self.state = "P_STORE"
            self.store = Fetch(store_argv(self.dest, self.target,
                                          "APPEND" in self.cmd.options),
                               self.runner, input=body)
            return
        self._put_failed("unexpected reply from the PC: %s" % data[:16].hex())

    def _put_failed(self, why: str) -> None:
        self.result = why
        log.warning("%s: IND$FILE PUT: %s", self.name, why)
        self.message = "TRANS00 snahost: %s" % why[:62]
        self.state = "P_CLOSE"
        self._send_wsf(dft_close())

    def on_negative(self, sense: bytes) -> None:
        """The PC refused something we sent (PCOMM refuses the FT:MSG Close
        with 1003): nothing more will come for this transfer."""
        if self.state == "MSG_CLOSE":
            log.info("%s: IND$FILE (DFT): the PC refused the FT:MSG Close "
                     "(%s); done", self.name, sense.hex())
            self.finished = True

    def on_key(self, aid: str) -> None:
        if aid == "PF2" or (aid == "ENTER" and self.state not in self.PRE):
            log.info("%s: IND$FILE (DFT): %s from the PC; ending",
                     self.name, aid)
            self.result = self.result or "ended by the PC"
            self.finished = True
