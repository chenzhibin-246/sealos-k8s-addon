"""NFSv4 helper units. Only used for this installer's local server."""
import os
from pathlib import Path
import stat
import subprocess as sp
import time

import nfs_disk as disk
from offline import read, require, run


def pipe_location(release):
    # Jammy's /etc/nfs.conf specifies /run/rpc_pipefs. Its systemd generator
    # overrides the static vendor target, which still names the Rocky path.
    values = dict(line.split("=", 1) for line in release.splitlines() if "=" in line)
    if (values.get("ID", "").strip('"'), values.get("VERSION_ID", "").strip('"')) == ("ubuntu", "22.04"):
        return Path("/run/rpc_pipefs"), "run-rpc_pipefs.mount"
    return Path("/var/lib/nfs/rpc_pipefs"), "var-lib-nfs-rpc_pipefs.mount"


OS_RELEASE = Path("/etc/os-release")
PIPE, MOUNT = pipe_location(OS_RELEASE.read_text() if OS_RELEASE.is_file() else "")
TARGET = "rpc_pipefs.target"
TRACKER = "nfsdcld.service"
IDMAP = "nfs-idmapd.service"
UNITS = (MOUNT, TARGET, TRACKER, IDMAP)
MOUNTINFO = Path("/proc/self/mountinfo")
CLIENTS = Path("/proc/fs/nfsd/clients")
CLD = PIPE / "nfsd/cld"
PROC = Path("/proc")


def mounted():
    """A target may remain active after a reinstall and manual unmount."""
    disk.trusted(PIPE)
    mounts = [row for row in MOUNTINFO.read_text().splitlines() if row.split()[4] == str(PIPE)]
    require(len(mounts) <= 1, f"{PIPE} 有重叠挂载，拒绝操作")
    if not mounts:
        require(not PIPE.exists() or (PIPE.is_dir() and not any(PIPE.iterdir())),
                f"{PIPE} 不是空目录，拒绝覆盖")
        return False
    row = mounts[0]
    require(row.split()[3] == "/" and row.partition(" - ")[2].split()[0] == "rpc_pipefs",
            f"{PIPE} 已被其他文件系统占用，拒绝操作")
    return True


def states():
    fields = "Id,LoadState,ActiveState,SubState,Result,MainPID,Where,What,Type"
    text = read("systemctl", "show", "--property=" + fields, *UNITS, timeout=15)
    units = {}
    for block in text.split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        units[props.get("Id")] = props
    for name in UNITS:
        p = units.get(name, {})
        require(p.get("LoadState") == "loaded" and p.get("ActiveState") in ("active", "inactive", "failed"),
                f"{name} 缺失、被屏蔽或状态不稳定，请检查 NFS 服务包和 systemctl status {name}")
    mount = units[MOUNT]
    require((mount.get("Where"), mount.get("What"), mount.get("Type")) ==
            (str(PIPE), "sunrpc", "rpc_pipefs"), f"{MOUNT} 配置不匹配，拒绝操作")
    return units


def pending(units=None):
    if units is None:
        units = states()
    present = mounted()
    todo = []
    for name in UNITS:
        p = units[name]
        active = p["ActiveState"] == "active"
        if name == MOUNT:
            require(present == active and (not present or p.get("SubState") == "mounted"),
                    f"{MOUNT} 与实际挂载不一致，请检查 findmnt -M {PIPE}")
        if not active:
            todo.append(name)
        elif name in (TRACKER, IDMAP):
            require(p.get("SubState") == "running" and p.get("Result") == "success"
                    and int(p.get("MainPID", "0")) > 0, f"{name} 进程状态异常，请检查 systemctl status {name}")
    return todo


def missing_pipe():
    """Only ENOENT warrants considering a restart. Never guess on access errors."""
    try:
        path = CLD.lstat()
    except FileNotFoundError:
        return True
    require(stat.S_ISFIFO(path.st_mode), f"无效的 NFS 跟踪管道 {CLD}")
    return False


def plan(active):
    units = states()
    todo = pending(units)
    if todo:
        print("NFS 辅助依赖待启动（正式执行时按顺序处理）", *todo, flush=True)
    if active and missing_pipe():
        print("未发现 nfsd/cld。先恢复辅助服务，若仍缺失，须在维护窗口核对 --restart-nfs-if-idle", flush=True)
    elif active and not todo:
        check_tracker(units)
        print("NFS 辅助依赖已就绪", *UNITS, flush=True)


def prepare():
    # Start the actual mount even if the target is already active. nfs-idmapd
    # binds to nfs-server: never let it bring up an unconfigured server.
    for name in pending():
        if name == IDMAP:
            continue
        print("启动 NFS 依赖", name, flush=True)
        run("systemctl", "start", name, timeout=60)
        if name == MOUNT:
            require(mounted(), f"{MOUNT} 启动后未发现 rpc_pipefs 挂载")


def require_idle():
    require(not any(CLIENTS.iterdir()), "仍有 NFSv4 客户端，拒绝重启")
    require(not any(row.partition(" - ")[2].split()[0] in ("nfs", "nfs4")
                    for row in MOUNTINFO.read_text().splitlines()), "本机仍有 NFS 挂载，拒绝重启")
    require(not read("ss", "-Hnt", "state", "established", "( sport = :2049 )", timeout=10),
            "仍有 NFS TCP 连接，拒绝重启")


def check_tracker(units):
    # NFSD chooses client tracking at startup. With UMH fallback, nfsdcld
    # can be running without a kernel pipe even after rpc_pipefs is repaired.
    require(not missing_pipe(), "缺少 nfsd/cld，内核未接入 nfsdcld。请评估维护窗口及 --restart-nfs-if-idle")
    pipe = CLD.lstat()
    pid = int(units[TRACKER]["MainPID"])
    require(pid > 0, "nfsdcld 已退出")
    for fd in (PROC / str(pid) / "fd").iterdir():
        try:
            if os.path.samestat(pipe, fd.stat()):
                return
        except FileNotFoundError:
            continue
    raise RuntimeError("nfsdcld 未打开当前 nfsd/cld 管道，请检查客户端跟踪状态")


def verify(server):
    """Read-only. A successful start of a forking daemon alone isn't health."""
    units = states()
    todo = pending(units)
    require(not todo, "NFS 依赖未就绪 " + " ".join(todo) + "，请先执行 setup-nfs --check-only")
    require(all((PIPE / d).is_dir() for d in ("nfs", "nfsd")),
            f"{PIPE} 缺少 nfs 或 nfsd 通道目录")
    check_tracker(units)
    try:
        run("rpcinfo", "-n", "2049", "-t", server, "100003", "4", stdout=sp.DEVNULL, timeout=10)
    except (OSError, sp.SubprocessError) as exc:
        raise RuntimeError(f"{server}:2049 NFSv4 RPC 探测失败，请检查 rpcinfo 和 nfs-server") from exc
    print("NFSv4 RPC 2049、rpc_pipefs 挂载、nfsd/cld 管道和辅助服务通过", PIPE, TRACKER, IDMAP, flush=True)


def finish(server):
    if IDMAP in pending():
        run("systemctl", "is-active", "--quiet", "nfs-server", timeout=15)
        print("启动 NFS 依赖", IDMAP, flush=True)
        run("systemctl", "start", IDMAP, timeout=60)
    # On Rocky the tracker may fork successfully then exit on a missing pipe.
    time.sleep(1)
    verify(server)
