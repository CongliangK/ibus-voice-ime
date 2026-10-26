#!/usr/bin/env python3
"""Private, offline cloud-LLM setup. Never accept credentials in argv/stdin."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import getpass
import json
import os
from pathlib import Path
import secrets
import signal
import stat
import sys
import warnings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from ibus_voice_ime import config  # noqa: E402
from ibus_voice_ime.text import llm_cloud_config  # noqa: E402


class SafeError(Exception):
    """Only fixed, credential-free diagnostics may reach stderr."""


class Parser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        if message:
            sys.stderr.write(message)

    def error(self, message):
        # Unknown argv might itself contain a credential: never echo it.
        self.exit(1, "参数错误：仅支持 --dry-run、--non-interactive、--help。\n")


def _parent_fd(path: Path, *, create: bool) -> int | None:
    """Walk directory descriptors, never follow symlinks (including ancestors)."""
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in path.parent.parts[1:]:
            try:
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    return None
                try:
                    os.mkdir(component, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
                raise SafeError("配置目录链可被其他用户写入，已拒绝。")
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise SafeError("配置父目录必须由当前用户所有且不可被其他用户写入。")
        result, fd = fd, -1
        return result
    finally:
        if fd >= 0:
            os.close(fd)


def _fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_nlink)


class ConfigStore:
    def __init__(self, path: Path):
        self.path = Path(os.path.abspath(path))
        # Do not put a key into a checkout or the general wizard config.
        resolved = self.path.resolve()
        if (self.path.is_relative_to(ROOT) or resolved.is_relative_to(ROOT)
                or any(os.path.lexists(parent / ".git")
                       for candidate in (self.path, resolved) for parent in candidate.parents)):
            # .git files also mark linked worktrees/submodules, not only .git/.
            # Match the ASR private-credential boundary for arbitrary checkouts.
            raise SafeError("拒绝将私有 LLM 配置写入仓库。")
        if self.path.name == "config.json" or self.path.resolve() == config.user_config_path().resolve():
            raise SafeError("拒绝将密钥写入通用向导配置。")
        self.fd = _parent_fd(self.path, create=False)
        self.original = None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _open(self):
        if self.fd is None:
            return None
        try:
            fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        except FileNotFoundError:
            return None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            os.close(fd)
            raise SafeError("已有配置必须是当前用户的普通文件，且不能是硬链接。")
        return fd

    def read(self):
        fd = self._open()
        if fd is None:
            return {}
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            self.original = os.fstat(stream.fileno())
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise SafeError("已有配置过大，已保留原文件。")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            raise SafeError("已有配置 JSON 损坏，已保留原文件。") from None
        if not isinstance(data, dict):
            raise SafeError("已有配置根节点不是对象，已保留原文件。")
        return data

    def save(self, data):
        # Serialization and validation happen before creating any directories.
        encoded = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        if self.fd is None:
            self.fd = _parent_fd(self.path, create=True)
        current = self._open()
        if current is None:
            unchanged = self.original is None
        else:
            try:
                unchanged = self.original is not None and _fingerprint(os.fstat(current)) == _fingerprint(self.original)
            finally:
                os.close(current)
        if not unchanged:
            raise SafeError("配置在交互期间已变化，已拒绝覆盖，请重试。")
        # Relative names are anchored to the checked parent descriptor. O_EXCL
        # creates a new inode private from birth; never chmod/open the old file.
        temp = ".llm-" + secrets.token_hex(16) + ".tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                # Retain stricter owner permissions instead of widening 0400.
                mode = 0o600 if self.original is None else stat.S_IMODE(self.original.st_mode) & 0o600
                os.fchmod(stream.fileno(), mode)
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path.name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        finally:
            # Only our freshly-created random temporary name, never the target.
            try:
                os.unlink(temp, dir_fd=self.fd)
            except FileNotFoundError:
                pass


@contextmanager
def _hidden_input_signals():
    """Unwind getpass's termios finally on termination; keep caller state."""
    def cancel(signum, frame):
        # Raising also interrupts a blocked read; a flag alone could hang.
        raise KeyboardInterrupt

    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, cancel)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _ask(tty, label: str, *, present: bool) -> str:
    suffix = "已配置，回车保持" if present else "未设置，回车采用默认/留空"
    print(f"{label} [{suffix}]：", end="", file=sys.stderr, flush=True)
    line = tty.readline()
    if not line:
        raise EOFError
    return line.strip()


def _integer(value: str, name: str, minimum: int, maximum: int | None = None) -> int:
    if not value.isascii() or not value.isdigit():
        raise SafeError(f"{name} 需为正整数。")
    try:
        number = int(value)
    except ValueError:
        raise SafeError(f"{name} 需为正整数。") from None
    if number < minimum or (maximum is not None and number > maximum):
        raise SafeError(f"{name} 超出允许范围。")
    return number


def main(argv=None) -> int:
    parser = Parser(description="离线配置私有云端 LLM；不测试 API、不查询模型。所有提示写 stderr。")
    parser.add_argument("--dry-run", action="store_true", help="安全跳过，不读取配置/密钥、不打开终端、不写入")
    parser.add_argument("--non-interactive", action="store_true", help="安全跳过，保留已有配置")
    args = parser.parse_args(argv)
    if args.dry_run or args.non_interactive:
        print("已安全跳过 LLM 私有配置（不读取密钥、不写入、不联网）。", file=sys.stderr)
        return 0
    try:
        tty = open("/dev/tty", "r", encoding="utf-8")
    except OSError:
        print("LLM 配置需要交互终端；已跳过。请在终端运行 scripts/setup-llm-cloud.sh。", file=sys.stderr)
        return 2
    store = None
    try:
        with tty:
            store = ConfigStore(llm_cloud_config.config_path())
            data = store.read()
            print("云端 LLM 私有配置：回车保留已有值，Ctrl+C/Ctrl+D 取消；不联网、不查询模型。", file=sys.stderr)
            for name, label in (("base_url", "base_url（OpenAI兼容根地址，通常以 /v1 结尾）"),
                                ("model", "model（服务商精确模型 ID）"),
                                ("max_input_tokens", "max_input_tokens 输入token保守估算预算（非精确模型分词；省略=不限制，输入 - 清除）"),
                                ("max_tokens", f"max_tokens 输出token上限 [{llm_cloud_config.MIN_MAX_TOKENS},{llm_cloud_config.MAX_MAX_TOKENS}]，新配置默认1024；本地防误配上界，非服务商支持承诺")):
                value = _ask(tty, label, present=name in data)
                if not value:
                    continue
                if name == "max_input_tokens":
                    if value == "-":
                        data.pop(name, None)
                    else:
                        data[name] = _integer(value, name, 1)
                elif name == "max_tokens":
                    data[name] = _integer(value, name, llm_cloud_config.MIN_MAX_TOKENS, llm_cloud_config.MAX_MAX_TOKENS)
                else:
                    data[name] = value
            with _hidden_input_signals(), warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                key = getpass.getpass("API Key（隐藏输入；回车保留已有 Key，无旧 Key 时不可留空）：", stream=sys.stderr).strip()
            if key:
                data["api_key"] = key
            if not isinstance(data.get("api_key"), str) or not data["api_key"].strip():
                raise SafeError("未提供 API Key，未生成配置；请重新运行或取消。")
            problems = []
            llm_cloud_config._validate(data, problems)
            if problems:
                # Validators may describe malformed values supplied by an old
                # file. Never echo those values (they might contain a key).
                raise SafeError("LLM 配置校验失败；请检查地址、精确模型 ID、Key 和预算范围；原文件未改动。")
            data.setdefault("enabled", True)
            data.setdefault("max_tokens", llm_cloud_config.DEFAULT_MAX_TOKENS)
            store.save(data)
            print("LLM 私有配置已原子保存；密钥不展示，额外字段/提示词保留。输入预算仅本地保守估算，超限保留完整原文。", file=sys.stderr)
            return 0
    except (KeyboardInterrupt, EOFError):
        print("\n已取消 LLM 配置，原文件未改动。", file=sys.stderr)
        return 130
    except SafeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, UnicodeError, getpass.GetPassWarning):
        print("LLM 私有配置读取/校验/写入失败，原文件未改动；请检查文件权限与路径安全。", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
