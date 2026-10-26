"""Real controlling-PTY driver; no helper or terminal IO mocks."""
from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import subprocess
import termios
import time


class ControllingTTY:
    def __init__(self, command, *, env, interactive=False):
        self.master, self.slave = pty.openpty()
        # Give the real menu enough room, without depending on the user's TTY.
        import struct
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 180, 0, 0))
        self.original = termios.tcgetattr(self.slave)
        self.output = {'tty': bytearray(), 'stdout': bytearray(), 'stderr': bytearray()}
        self.pending = bytearray()
        self.process = None
        try:
            def control_terminal():
                fcntl.ioctl(self.slave, termios.TIOCSCTTY, 0)
            self.process = subprocess.Popen(
                command, env=env, stdin=self.slave if interactive else subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=self.slave if interactive else subprocess.PIPE,
                pass_fds=(self.slave,), start_new_session=True, preexec_fn=control_terminal)
            self.streams = {self.master: 'tty', self.process.stdout.fileno(): 'stdout'}
            if self.process.stderr is not None:
                self.streams[self.process.stderr.fileno()] = 'stderr'
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()

    def close(self):
        if self.process is not None:
            if self.process.poll() is None:
                # Also reap any setup/helper descendants on assertion failure.
                os.killpg(self.process.pid, signal.SIGKILL)
            self.process.communicate()
        os.close(self.master)
        os.close(self.slave)

    def _read(self, timeout):
        ready, _, _ = select.select(list(self.streams), [], [], timeout)
        for fd in ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                del self.streams[fd]
                continue
            self.output[self.streams[fd]].extend(chunk)
            self.pending.extend(chunk)
        return bool(ready)

    def text(self):
        return ''.join(bytes(value).decode(errors='replace') for value in self.output.values())

    def expect(self, prompt, timeout=10):
        deadline = time.monotonic() + timeout
        while prompt.encode() not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f'Timed out waiting for {prompt!r}: {self.text()}')
            self._read(min(remaining, 0.1))
            if self.process.poll() is not None and prompt.encode() not in self.pending:
                raise AssertionError(f'Exited {self.process.returncode} before {prompt!r}: {self.text()}')
        self.pending.clear()

    def send(self, answer):
        os.write(self.master, answer)

    def assert_hidden(self):
        if termios.tcgetattr(self.slave)[3] & termios.ECHO:
            raise AssertionError('Secret prompt did not disable terminal echo')

    def finish(self, timeout=15):
        deadline = time.monotonic() + timeout
        while self.process.poll() is None:
            if time.monotonic() >= deadline:
                raise AssertionError(f'Child did not exit: {self.text()}')
            self._read(min(0.1, max(0, deadline - time.monotonic())))
        while self._read(0):
            pass
        if termios.tcgetattr(self.slave) != self.original:
            raise AssertionError('Terminal attributes were not restored')
        return self.process.returncode
