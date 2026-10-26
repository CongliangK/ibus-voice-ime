"""真实 PTY 上的信号/read 入口边界与调用方状态恢复回归。"""
import errno
import fcntl
import io
import os
from pathlib import Path
import pty
import runpy
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SELECTOR = ROOT / "scripts/tui-select.py"


class TuiSignalWakeupTest(unittest.TestCase):
    def run_boundary(self, boundary, capture=False):
        # 在真实读取前排队信号，暂不让 Python callback 抛异常：确定性模拟
        # C handler 已运行、Python callback 尚未执行的 read 入口窗口。
        # 不向终端补字节，不重发信号；没有 wakeup pipe 的旧实现会超时。
        wrapper = """import os, runpy, signal, sys, termios
namespace = runpy.run_path(sys.argv.pop(1))
globals_ = namespace['main'].__globals__
boundary = sys.argv.pop(1)
reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
old_writer = signal.set_wakeup_fd(writer)
signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
previous = {sig: signal.getsignal(sig) for sig in signals}
fd_count = len(os.listdir('/proc/self/fd'))
name = 'capture_read' if '--capture' in sys.argv else 'read_key'
original = globals_[name]
def at_boundary(fd):
    if boundary == 'eof':
        attrs = termios.tcgetattr(fd)
        attrs[3] |= termios.ICANON
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        os.write(2, b'EOF_READY')
    else:
        sig = getattr(signal, boundary)
        signal.signal(sig, lambda signum, frame: None)
        os.kill(os.getpid(), sig)
    return original(fd)
globals_[name] = at_boundary
try:
    rc = namespace['main']()
    assert all(signal.getsignal(sig) is previous[sig] for sig in signals)
    current_writer = signal.set_wakeup_fd(writer)
    assert current_writer == writer, 'caller wakeup fd not restored'
    assert globals_['_WAKEUP_READ_FD'] is None, 'reader state not restored'
    assert len(os.listdir('/proc/self/fd')) == fd_count, 'selector leaked fd'
finally:
    signal.set_wakeup_fd(old_writer)
    os.close(reader)
    os.close(writer)
sys.exit(rc)
"""
        master, slave = pty.openpty()
        process = None
        try:
            saved = termios.tcgetattr(slave)
            # tcsetwinsize 从 Python 3.11 才提供；CI 的 3.10 使用相同 ioctl。
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 30, 0, 0))
            args = ["--capture"] if capture else ["--", "第一项", "第二项"]
            process = subprocess.Popen(
                [sys.executable, "-c", wrapper, str(SELECTOR), boundary, *args],
                stdin=slave, stdout=slave, stderr=subprocess.PIPE)
            decoration = b""
            if boundary == "eof":
                deadline = time.monotonic() + 5
                while b"EOF_READY" not in decoration:
                    remaining = deadline - time.monotonic()
                    self.assertGreater(remaining, 0, "EOF boundary not ready")
                    self.assertTrue(select.select([process.stderr], [], [], remaining)[0])
                    chunk = os.read(process.stderr.fileno(), 4096)
                    self.assertTrue(chunk, "selector exited before EOF boundary")
                    decoration += chunk
                # canonical 空行上的 VEOF 会让真实 PTY read 返回 b''；raw 的
                # Ctrl+D 本身只是普通字节，不能假充 EOF 测试。
                os.write(master, b"\x04")
            _, tail = process.communicate(timeout=5)
            decoration += tail
            self.assertEqual(process.returncode, 1 if boundary == "eof" else 130,
                             decoration.decode(errors="replace"))
            self.assertEqual(termios.tcgetattr(slave), saved, "完整 termios 未恢复")
            self.assertIn(b"\x1b[?25h", decoration, "光标未恢复")
            self.assertNotIn(b"Traceback", decoration)
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
            os.close(master)
            os.close(slave)

    def test_signal_queued_at_read_boundary_exits_without_input(self):
        for capture in (False, True):
            for sig in ("SIGINT", "SIGTERM", "SIGHUP"):
                with self.subTest(capture=capture, sig=sig):
                    self.run_boundary(sig, capture)

    def test_real_tty_eof_restores_terminal_and_caller_state(self):
        for capture in (False, True):
            with self.subTest(capture=capture):
                self.run_boundary("eof", capture)

    def test_nested_terminal_modes_restore_wakeup_fds_and_termios(self):
        namespace = runpy.run_path(str(SELECTOR))
        globals_ = namespace["read_byte"].__globals__
        master, slave = pty.openpty()
        reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        previous_writer = signal.set_wakeup_fd(writer)
        saved = termios.tcgetattr(slave)
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        previous = {sig: signal.getsignal(sig) for sig in signals}
        try:
            with os.fdopen(os.dup(slave), "rb", buffering=0) as terminal:
                with mock.patch.object(sys, "stdin", terminal), mock.patch.object(sys, "stderr", io.StringIO()):
                    with namespace["terminal_mode"]():
                        outer_reader = globals_["_WAKEUP_READ_FD"]
                        outer_writer = signal.set_wakeup_fd(-1)
                        signal.set_wakeup_fd(outer_writer)
                        outer_attrs = termios.tcgetattr(slave)
                        with namespace["terminal_mode"]():
                            inner_reader = globals_["_WAKEUP_READ_FD"]
                            inner_writer = signal.set_wakeup_fd(-1)
                            signal.set_wakeup_fd(inner_writer)
                            self.assertNotEqual(inner_reader, outer_reader)
                        self.assertEqual(globals_["_WAKEUP_READ_FD"], outer_reader)
                        self.assertEqual(signal.set_wakeup_fd(outer_writer), outer_writer)
                        self.assertEqual(termios.tcgetattr(slave), outer_attrs)
                        for fd in (inner_reader, inner_writer):
                            with self.assertRaises(OSError) as raised:
                                os.fstat(fd)
                            self.assertEqual(raised.exception.errno, errno.EBADF)
            self.assertIsNone(globals_["_WAKEUP_READ_FD"])
            self.assertEqual(signal.set_wakeup_fd(writer), writer)
            self.assertEqual(termios.tcgetattr(slave), saved)
            self.assertTrue(all(signal.getsignal(sig) is previous[sig] for sig in signals))
            for fd in (outer_reader, outer_writer):
                with self.assertRaises(OSError) as raised:
                    os.fstat(fd)
                self.assertEqual(raised.exception.errno, errno.EBADF)
        finally:
            signal.set_wakeup_fd(previous_writer)
            os.close(reader)
            os.close(writer)
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    unittest.main()
