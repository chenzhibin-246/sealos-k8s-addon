"""Pinned Linux amd64 K9s client for the first control plane only."""
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile

from offline import KIT, digest, read, require

VERSION = "v0.60.0"
FILENAME = "k9s_Linux_amd64.tar.gz"
URL = f"https://github.com/derailed/k9s/releases/download/{VERSION}/{FILENAME}"
ARCHIVE_SHA = "5a85507b091a02d5891c90c2265d94f3ceb87b37bd9104f463fb919e7d71c53d"
BINARY_SHA = "0b5f0b34bfda10e0707997a3c806ff72adccce2f00262212d33efaf412960c53"
ARCHIVE = KIT / "tools" / FILENAME
TARGET = Path("/usr/local/bin/k9s")


def check_archive(path):
    require(path.is_file() and not path.is_symlink() and digest(path) == ARCHIVE_SHA,
            f"缺少 K9s {VERSION} 离线包或 SHA-256 不一致 {path}")


def preflight(replace=False):
    check_archive(ARCHIVE)
    require(not TARGET.is_symlink(), f"拒绝覆盖符号链接 {TARGET}")
    if not TARGET.exists():
        existing = shutil.which("k9s")
        require(not existing, f"发现其他路径的 K9s {existing}，请先核对安装来源")
        return
    require(TARGET.is_file(), f"安装目标不是普通文件 {TARGET}")
    require(replace or digest(TARGET) == BINARY_SHA,
            f"已有不同版本 {TARGET}，如需备份并替换请使用 install-k9s --replace")


def verify_binary(path):
    require(path.is_file() and not path.is_symlink() and digest(path) == BINARY_SHA,
            f"K9s 二进制校验失败 {path}")
    # Keep the version probe isolated from the operator's kubeconfig and settings.
    with tempfile.TemporaryDirectory() as tmp:
        env = {"HOME": tmp, "PATH": os.environ["PATH"], "KUBECONFIG": os.devnull,
               "NO_COLOR": "1", "XDG_CONFIG_HOME": tmp, "XDG_CACHE_HOME": tmp,
               "XDG_STATE_HOME": tmp, "XDG_DATA_HOME": tmp}
        result = read(path, "version", "--short", env=env, timeout=15)
    require(re.search(r"^Version:?\s+v?" + re.escape(VERSION[1:]) + r"\s*$", result, re.M),
            f"K9s 版本不匹配，期望 {VERSION}")


def install(replace=False):
    preflight(replace)
    if TARGET.exists() and digest(TARGET) == BINARY_SHA and os.access(TARGET, os.X_OK):
        verify_binary(TARGET)
        print("K9s 已就绪", VERSION, TARGET)
        return
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    # Use the same filesystem for staging and replacement. Never extract other entries.
    with tempfile.TemporaryDirectory(dir=TARGET.parent) as tmp:
        binary = Path(tmp) / "k9s"
        with tarfile.open(ARCHIVE, "r:gz") as archive:
            member = archive.getmember("k9s")
            require(member.isfile(), "K9s 归档中的二进制必须是普通文件")
            with archive.extractfile(member) as src, binary.open("xb") as dst:
                shutil.copyfileobj(src, dst)
        binary.chmod(0o755)
        verify_binary(binary)
        if TARGET.exists() and digest(TARGET) != BINARY_SHA:
            require(replace and not TARGET.is_symlink(), "已有 K9s，停止替换")
            backup = TARGET.with_name("k9s.bak-" + digest(TARGET)[:16])
            require(not backup.is_symlink(), f"无效备份路径 {backup}")
            if backup.exists():
                require(backup.is_file() and digest(backup) == digest(TARGET),
                        f"已有不同内容的备份 {backup}")
            else:
                os.link(TARGET, backup)
            print("已保留原 K9s", backup)
        os.replace(binary, TARGET)
    print("K9s 已安装并通过校验", VERSION, TARGET)


def verify_view(view, names, config):
    """Read-only UI smoke test in an isolated PTY. Keep terminal data off logs."""
    import fcntl
    import pty
    import select
    import struct
    import signal
    import termios
    import time

    require(view in ("nodes", "pods") and names, "K9s 缺少核对目标")
    verify_binary(TARGET)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"HOME": tmp, "PATH": os.environ["PATH"], "KUBECONFIG": config,
               "TERM": "xterm-256color", "LANG": "C.UTF-8", "XDG_CONFIG_HOME": tmp,
               "XDG_CACHE_HOME": tmp, "XDG_STATE_HOME": tmp, "XDG_DATA_HOME": tmp}
        pid, fd = pty.fork()
        if not pid:
            try:
                size = struct.pack("HHHH", min(1000, len(names) + 35), 320, 0, 0)
                fcntl.ioctl(1, termios.TIOCSWINSZ, size)
                os.execve(TARGET, [str(TARGET), "--readonly", "-A", "-c", view], env)
            finally:
                os._exit(1)
        try:
            deadline = time.monotonic() + 30
            data = b""
            while time.monotonic() < deadline:
                if not select.select([fd], [], [], 0.5)[0]:
                    continue
                try:
                    chunk = os.read(fd, 131072)
                except OSError:
                    break
                if not chunk:
                    break
                data = (data + chunk)[-4194304:]
                text = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", data)
                if all(name.encode() in text for name in names):
                    print("K9s 只读终端已核对", view, len(names))
                    return
            raise RuntimeError(f"K9s {view} 未显示所有目标，请核对视图或过滤条件")
        finally:
            os.close(fd)
            for _ in range(20):
                if os.waitpid(pid, os.WNOHANG)[0]:
                    break
                time.sleep(0.1)
            else:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
