"""Private ASR credentials; never put keys in ordinary config or argv.

CLI: ``python -m ibus_voice_ime.asr.cloud_credentials siliconflow
status|save|configure``. Status emits only {status, source}, exit 0/1/2 for
ready/missing/invalid. Save reads stdin only. Configure owns its hidden TTY
input; --dry-run/--non-interactive skip before touching the filesystem/TTY.
Missing/cancelled configure exits 1, invalid/unsafe input exits 2, Ctrl-C 130.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import sys
import warnings

from ibus_voice_ime import config

_MAX_BYTES = 1048576
_ROOT = Path(__file__).resolve().parents[3]


class CredentialError(RuntimeError):
    """Invalid or unsafe credential storage (messages never contain keys)."""


class Parser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        if message:
            sys.stderr.write(message)

    def error(self, message):
        # Unknown options, providers or actions might themselves be credentials.
        self.exit(2, "参数错误：仅支持 siliconflow status|save|configure、--dry-run、--non-interactive、--help。\n")


def _path() -> Path:
    override = os.environ.get("VOICE_IME_ASR_SECRETS_CONFIG")
    if override:
        path = Path(os.path.abspath(os.path.expanduser(override)))
    else:
        root = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        path = Path(os.path.abspath(root)) / "ibus-voice-ime" / "asr-secrets.json"
    try:
        resolved = path.resolve()
        ordinary = config.user_config_path().resolve()
    except (OSError, RuntimeError) as exc:
        raise CredentialError("凭据路径无效") from exc
    # Private overrides are not an escape hatch into a tracked checkout or the
    # ordinary wizard configuration. Check aliases before any read or creation.
    if (path.is_relative_to(_ROOT) or resolved.is_relative_to(_ROOT)
            or any(os.path.lexists(parent / ".git")
                   for candidate in (path, resolved) for parent in candidate.parents)):
        # A .git file also marks linked worktrees/submodules, not just .git/.
        raise CredentialError("拒绝将私有 ASR 凭据写入仓库")
    if path.name == "config.json" or resolved == ordinary:
        raise CredentialError("拒绝将密钥写入通用向导配置")
    return path


def _key(value: object) -> str:
    if not isinstance(value, str):
        raise CredentialError("API Key 格式无效")
    value = value.strip()
    if len(value) > 16384 or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        raise CredentialError("API Key 格式无效")
    return value


def _parent_fd(path: Path, *, create: bool = False) -> int:
    """Walk using directory descriptors: refuse symlinks, including ancestors."""
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parent.parts[1:]:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            raise CredentialError("凭据目录必须归当前用户所有且不可被其他用户写入")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_at(fd: int, name: str) -> tuple[dict, tuple[int, int] | None]:
    try:
        secret_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return {"version": 1}, None
    with os.fdopen(secret_fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise CredentialError("凭据必须是当前用户所有的 0600 私有普通文件（无链接）")
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise CredentialError("凭据文件过大")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise CredentialError("凭据 JSON 无效") from exc
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise CredentialError("凭据文件版本无效（需要 version:1）")
    provider = data.get("siliconflow", {})
    if not isinstance(provider, dict):
        raise CredentialError("SiliconFlow 凭据结构无效")
    if "api_key" in provider:
        _key(provider["api_key"])
    return data, (info.st_dev, info.st_ino)


def _read_file() -> dict:
    path = _path()
    try:
        fd = _parent_fd(path)
    except FileNotFoundError:
        return {"version": 1}
    except OSError as exc:
        raise CredentialError("无法安全读取凭据目录") from exc
    try:
        return _read_at(fd, path.name)[0]
    except OSError as exc:
        raise CredentialError("无法安全读取凭据文件") from exc
    finally:
        os.close(fd)


def _resolve() -> tuple[str, str]:
    for name in ("VOICE_IME_SILICONFLOW_API_KEY", "SILICONFLOW_API_KEY"):
        if os.environ.get(name, "").strip():
            return _key(os.environ[name]), "env"
    name = config.env_str("VOICE_IME_SILICONFLOW_API_KEY_SECRET", "SILICONFLOW_API_KEY") or ""
    if name and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise CredentialError("api_key_secret 必须是合法环境变量名")
    if name and os.environ.get(name, "").strip():
        return _key(os.environ[name]), "secret_env"
    value = _read_file().get("siliconflow", {}).get("api_key", "")
    key = _key(value)
    return key, "file" if key else "none"


def resolve_siliconflow_api_key() -> str:
    """Explicit aliases > configured injected environment secret > private file.

    Return '' if unconfigured; raise CredentialError for invalid/unsafe data.
    Only read inherited environment/private credentials; never fetch or access the network.
    """
    return _resolve()[0]


def save_siliconflow_api_key(value: str) -> None:
    """Atomically save a key as 0600, preserving all unknown private fields."""
    value = _key(value)
    if not value:
        raise CredentialError("API Key 不能为空")
    path = _path()
    fd = None
    temp = ".asr-secrets-" + secrets.token_hex(12)
    try:
        fd = _parent_fd(path, create=True)
        data, identity = _read_at(fd, path.name)
        original = copy.deepcopy(data)
        data.setdefault("siliconflow", {})["api_key"] = value
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(raw) > _MAX_BYTES:
            raise CredentialError("凭据文件过大")
        out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(out, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # Refuse changed/replaced targets rather than clobbering concurrent data.
        current, now = _read_at(fd, path.name)
        if now != identity or current != original:
            raise CredentialError("凭据文件已被其他进程更改，请重试")
        os.replace(temp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    except OSError as exc:
        raise CredentialError("无法安全保存凭据文件") from exc
    finally:
        if fd is not None:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass
            os.close(fd)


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


def _configure() -> int:
    existing, _ = _resolve()
    try:
        # Text r+ uses a seekable BufferedRandom and fails on real terminals.
        # This stream only writes prompts; getpass owns its separate /dev/tty
        # reader and restores echo even on Ctrl-C/EOF. Never read echoed stdin.
        with open("/dev/tty", "w", encoding="utf-8") as tty:
            print("硅基流动 API Key 仅保存到 0600 私有凭据文件，不切换后端、不联网。", file=tty, flush=True)
            prompt = "API Key（隐藏输入；回车保留已有凭据）: " if existing else "API Key（隐藏输入；回车取消）: "
            # getpass must never fall back to echoed input.
            with _hidden_input_signals(), warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                value = getpass.getpass(prompt, stream=tty)
    except (OSError, EOFError, getpass.GetPassWarning):
        print("未配置：无法获取安全终端输入。", file=sys.stderr)
        return 1
    if not value.strip():
        print("已保留已有凭据。" if existing else "未配置：已取消。", file=sys.stderr)
        return 0 if existing else 1
    save_siliconflow_api_key(value)
    print("凭据已安全保存。", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("provider", choices=["siliconflow"])
    parser.add_argument("action", choices=["status", "save", "configure"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--non-interactive", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "configure" and (args.dry_run or args.non_interactive):
        print("跳过凭据交互（dry-run/non-interactive）。", file=sys.stderr)
        return 0
    try:
        if args.action == "status":
            key, source = _resolve()
            print(json.dumps({"status": "ready" if key else "missing", "source": source}))
            return 0 if key else 1
        if args.action == "save":
            value = sys.stdin.read(16386)
            save_siliconflow_api_key(value)
            print("凭据已安全保存。", file=sys.stderr)
            return 0
        return _configure()
    except CredentialError:
        if args.action == "status":
            print(json.dumps({"status": "invalid", "source": "none"}))
        else:
            print("凭据无效或文件不安全；请检查 version:1、0600 权限及文件所有者。", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已取消；原凭据未更改。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
