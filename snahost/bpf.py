# SPDX-License-Identifier: GPL-3.0-or-later
"""Raw Ethernet send/receive on macOS (and the BSDs) via /dev/bpf.

Needs root.  No third-party packages: the ioctls are issued with fcntl.
"""
from __future__ import annotations

import errno
import fcntl
import os
import re
import struct
import subprocess
from typing import List

# ioctl numbers from <net/bpf.h> (_IOW/_IOR/_IO with group 'B').
BIOCGBLEN = 0x40044266
BIOCSBLEN = 0xC0044266
BIOCSETIF = 0x8020426C
BIOCIMMEDIATE = 0x80044270
BIOCSHDRCMPLT = 0x80044275
BIOCSSEESENT = 0x80044277
BIOCPROMISC = 0x20004269

# struct bpf_hdr on LP64 macOS: timeval32 (2 x int32), caplen, datalen, hdrlen
_BPF_HDR = struct.Struct("=IIIIH")
_BPF_ALIGN = 4


def _open_bpf() -> int:
    last = None
    for i in range(256):
        path = "/dev/bpf%d" % i
        try:
            return os.open(path, os.O_RDWR)
        except OSError as e:
            last = e
            if e.errno == errno.EBUSY:
                continue
            if e.errno in (errno.EACCES, errno.EPERM):
                raise PermissionError(
                    "cannot open %s: run as root (sudo)" % path) from e
            if e.errno == errno.ENOENT:
                break
            raise
    raise OSError("no free /dev/bpf device (%s)" % last)


def interface_mac(ifname: str) -> bytes:
    out = subprocess.run(["/sbin/ifconfig", ifname], capture_output=True,
                         text=True, check=True).stdout
    m = re.search(r"\bether ([0-9a-fA-F:]{17})", out)
    if not m:
        raise ValueError("interface %s has no Ethernet address" % ifname)
    return bytes(int(x, 16) for x in m.group(1).split(":"))


class BpfTransport:
    """One BPF descriptor bound to an interface.  select()-able."""

    def __init__(self, ifname: str, promisc: bool = False,
                 bufsize: int = 65536):
        self.ifname = ifname
        self.fd = _open_bpf()
        try:
            fcntl.ioctl(self.fd, BIOCSBLEN, struct.pack("I", bufsize))
            fcntl.ioctl(self.fd, BIOCSETIF,
                        struct.pack("16s16x", ifname.encode()))
            fcntl.ioctl(self.fd, BIOCIMMEDIATE, struct.pack("I", 1))
            # We supply the source MAC ourselves (allows a made-up host MAC).
            fcntl.ioctl(self.fd, BIOCSHDRCMPLT, struct.pack("I", 1))
            # Don't hand us back our own transmitted frames.
            fcntl.ioctl(self.fd, BIOCSSEESENT, struct.pack("I", 0))
            if promisc:
                fcntl.ioctl(self.fd, BIOCPROMISC)
            self.blen = struct.unpack(
                "I", fcntl.ioctl(self.fd, BIOCGBLEN, b"\0" * 4))[0]
        except Exception:
            os.close(self.fd)
            raise
        self.mac = interface_mac(ifname)

    def fileno(self) -> int:
        return self.fd

    def recv(self) -> List[bytes]:
        data = os.read(self.fd, self.blen)
        frames = []
        off = 0
        while off + _BPF_HDR.size <= len(data):
            _s, _us, caplen, _dlen, hdrlen = _BPF_HDR.unpack_from(data, off)
            frames.append(bytes(data[off + hdrlen: off + hdrlen + caplen]))
            off += (hdrlen + caplen + _BPF_ALIGN - 1) & ~(_BPF_ALIGN - 1)
        return frames

    def send(self, frame: bytes) -> None:
        os.write(self.fd, frame)

    def close(self) -> None:
        os.close(self.fd)
