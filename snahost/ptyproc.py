# SPDX-License-Identifier: GPL-3.0-or-later
"""A program (normally ssh) running on a pseudo-terminal.

snahost runs as root for /dev/bpf, but the program must not: when started
through sudo, the child drops to the invoking user (SUDO_UID/SUDO_GID)
and gets that user's HOME, so ssh uses their keys, config and
known_hosts.  Run as root without sudo, spawning is refused."""
from __future__ import annotations

import errno
import fcntl
import os
import pwd
import signal
import struct
import termios
import time
from typing import Dict, List, Optional


class SpawnError(Exception):
    pass


def target_user() -> Optional[pwd.struct_passwd]:
    """The account the child runs as: None = this process's own (not root);
    the sudo caller's when root via sudo.  Raises when plain root."""
    if os.geteuid() != 0:
        return None
    uid = os.environ.get("SUDO_UID")
    if not uid or uid == "0":
        raise SpawnError("refusing to run a terminal program as root; "
                         "start snahost with sudo from your own account")
    return pwd.getpwuid(int(uid))


def user_env(user: Optional[pwd.struct_passwd]) -> Dict[str, str]:
    """The environment a program run for the user gets: their HOME and
    names, PATH, LANG and (when sudo kept it) their ssh-agent."""
    env = {"LANG": os.environ.get("LANG") or "en_US.UTF-8",
           "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")}
    if user is not None:
        env.update(HOME=user.pw_dir, USER=user.pw_name,
                   LOGNAME=user.pw_name, SHELL=user.pw_shell)
        if "SSH_AUTH_SOCK" in os.environ:        # sudo --preserve-env=...
            env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    else:
        for k in ("HOME", "USER", "LOGNAME", "SHELL", "SSH_AUTH_SOCK"):
            if k in os.environ:
                env[k] = os.environ[k]
    return env


def become(user: Optional[pwd.struct_passwd]) -> None:
    """In a child process: drop root for the user (no-op when not root)."""
    if user is not None:
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)
        os.chdir(user.pw_dir)


class PtyProcess:
    def __init__(self, argv: List[str], rows: int, cols: int,
                 term: str = "xterm-256color",
                 env: Optional[Dict[str, str]] = None):
        self.argv = argv
        user = target_user()
        child_env = user_env(user)
        child_env.update(TERM=term, LINES=str(rows), COLUMNS=str(cols))
        child_env.update(env or {})

        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))
        pid = os.fork()
        if pid == 0:                                   # child
            try:
                os.close(master)
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
                for fd in (0, 1, 2):
                    os.dup2(slave, fd)
                if slave > 2:
                    os.close(slave)
                become(user)
                os.execvpe(argv[0], argv, child_env)
            except BaseException as e:                 # noqa: BLE001
                os.write(2, ("snahost: cannot run %s: %s\r\n"
                             % (argv[0], e)).encode())
            os._exit(127)
        os.close(slave)
        self.pid, self.fd = pid, master
        os.set_blocking(master, False)
        self.exit_status: Optional[int] = None
        self._out = bytearray()

    def fileno(self) -> int:
        return self.fd

    def read(self) -> Optional[bytes]:
        """Whatever the program wrote; b"" if nothing yet; None at EOF."""
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return b""
        except OSError as e:
            if e.errno in (errno.EIO, errno.EBADF):
                return None
            raise
        return data if data else None

    def write(self, data: bytes) -> None:
        self._out += data
        self.flush()

    def flush(self) -> None:
        while self._out:
            try:
                n = os.write(self.fd, self._out)
            except BlockingIOError:
                return
            except OSError:
                self._out.clear()
                return
            del self._out[:n]

    def echo_off(self) -> bool:
        """True while the program has turned echo off (a password prompt)."""
        try:
            lflag = termios.tcgetattr(self.fd)[3]
        except termios.error:
            return False
        return not lflag & termios.ECHO and bool(lflag & termios.ICANON)

    def poll(self) -> Optional[int]:
        if self.exit_status is None:
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                pid, status = self.pid, 0
            if pid:
                self.exit_status = (os.WEXITSTATUS(status)
                                    if os.WIFEXITED(status)
                                    else 128 + os.WTERMSIG(status))
        return self.exit_status

    def close(self, grace: float = 1.0) -> None:
        """End the program and everything it started: SIGHUP to its
        process group (it is a session leader), the pty closed, then
        SIGKILL if it is still there after `grace` seconds.  Always reaped,
        so no zombie is left while snahost keeps running."""
        if self.poll() is None:
            self._signal_group(signal.SIGHUP)
        try:
            os.close(self.fd)
        except OSError:
            pass
        end = time.monotonic() + grace
        while self.poll() is None and time.monotonic() < end:
            time.sleep(0.02)
        if self.poll() is None:
            self._signal_group(signal.SIGKILL)
            try:
                os.waitpid(self.pid, 0)
            except ChildProcessError:
                pass
            self.exit_status = 128 + signal.SIGKILL
        self._signal_group(signal.SIGKILL)      # stragglers that ignore HUP

    def _signal_group(self, sig: int) -> None:
        try:
            os.killpg(self.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
