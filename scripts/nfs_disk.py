"""Guarded local XFS data disk for a single-node NFS export."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess as sp
import tempfile

from offline import read, require, run

FSTAB = Path("/etc/fstab")
DEVICE = r"/dev/(?:disk/by-id/)?[A-Za-z0-9][A-Za-z0-9_.:+-]*"
UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
SERIAL = r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}"


@dataclass(frozen=True)
class Disk:
    path: Path
    number: str
    serial: str
    size: int
    uuid: str


def trusted(path):
    """Never follow a link or let an unprivileged parent redirect a root write."""
    for item in reversed((path, *path.parents)):
        if not os.path.lexists(item):
            continue
        info = item.lstat()
        require(info.st_uid == 0 and not info.st_mode & 0o022 and
                (stat.S_ISDIR(info.st_mode) or
                 (item == path and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)),
                f"路径含链接、非 root 属主或权限不安全 {item}")


def contents(path):
    trusted(path)
    if not path.exists():
        return None
    require(path.is_file(), f"不是常规文件 {path}")
    return path.read_text()


def write_config(path, before, after):
    """Only add a new file or atomically update the exact file we inspected."""
    require(contents(path) == before, f"配置已变化，停止写入 {path}")
    if before == after:
        return
    path.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    trusted(path.parent)
    if before is None:
        with path.open("x") as dst:
            dst.write(after)
        path.chmod(0o644)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".before-sealos-",
                                     delete=False) as backup:
        backup.write(before.encode())
    print("原配置备份", backup.name, flush=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as dst:
        tmp = Path(dst.name)
    try:
        tmp.write_text(after)
        shutil.copystat(path, tmp)
        require(contents(path) == before, f"配置已变化，停止写入 {path}")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def validate_path(value, *, external=False):
    require((value == "/" and external) or
            re.fullmatch(r"(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)+", value),
            "NFS 路径必须为规范的绝对路径，不能包含空格、..、转义或特殊字符")
    path = Path(value)
    if not external:
        require(len(path.parts) >= 3 and path.parts[1] not in
                {"bin", "boot", "dev", "etc", "home", "lib", "lib64", "proc", "root",
                 "run", "sbin", "sys", "tmp", "usr", "var"} and
                not str(path).startswith(("/opt/sealos", "/opt/containerd", "/opt/cni")),
                "挂载点必须为独立的数据目录，如 /data/nfs-data/k8s_data")
    return path


def device_path(value):
    require(re.fullmatch(DEVICE, value),
            "数据盘请指定 /dev/ 下的独立整盘或 /dev/disk/by-id/ 稳定路径")
    path = Path(value)
    if not value.startswith("/dev/disk/by-id/"):
        require(not path.is_symlink(), "只允许 /dev/disk/by-id/ 下的设备链接")
    resolved = path.resolve(strict=True)
    require(resolved.parent == Path("/dev"), "数据盘链接未指向 /dev 下的设备")
    return resolved


def inspect_device(path):
    require(path.is_block_device(), f"不是块设备 {path}")
    data = json.loads(read("lsblk", "--json", "--bytes", "--paths", "--output",
                           "NAME,TYPE,MAJ:MIN,SIZE,RO,SERIAL,WWN,FSTYPE,UUID,MOUNTPOINT", path))
    items = data["blockdevices"]
    require(len(items) == 1, "无法唯一定位数据盘")
    dev = items[0]
    number = path.stat().st_rdev
    require(dev["name"] == str(path) and dev["type"] == "disk" and not dev.get("children")
            and dev["ro"] in (False, 0, "0") and int(dev["size"]) > 0
            and dev["maj:min"] == f"{os.major(number)}:{os.minor(number)}",
            "数据盘必须是可写整盘，不得有分区、LVM、RAID 或其他下级设备")
    holders = Path("/sys/dev/block") / dev["maj:min"] / "holders"
    require(not any(holders.iterdir()), "数据盘正在被其他块设备占用")
    serial = (dev["serial"] or dev["wwn"] or "").strip()
    require(re.fullmatch(SERIAL, serial), "无法可靠识别磁盘序列号或 WWN")
    return dev, Disk(path, dev["maj:min"], serial, int(dev["size"]), dev["uuid"] or "")


def check_blank(disk, *, defer_fuser=False):
    # A failed probe is not evidence of an empty disk. No wipe or force flags.
    sigs = read("wipefs", "--no-act", "--noheadings", "--output", "TYPE", disk.path)
    probe = sp.run(["blkid", "-p", disk.path], capture_output=True, timeout=30)
    require(not sigs and probe.returncode == 2 and not probe.stdout and not probe.stderr,
            "磁盘含签名或无法确认空盘，拒绝格式化")
    if not defer_fuser:
        busy = sp.run(["fuser", "-s", disk.path], capture_output=True, timeout=30)
        require(busy.returncode == 1 and not busy.stderr, "数据盘正在被进程使用或无法确认占用状态")
    fd = os.open(disk.path, os.O_RDONLY | os.O_EXCL | os.O_NOFOLLOW)
    try:
        number = os.fstat(fd).st_rdev
        require(disk.number == f"{os.major(number)}:{os.minor(number)}", "数据盘设备号变化")
        # Also catch raw data without a recognizable filesystem signature.
        block = 1024 * 1024
        last = disk.size - block
        require(last >= 0, "数据盘过小")
        zeros = bytes(block)
        for i in range(65):
            offset = (last * i // 64) & ~4095
            require(os.pread(fd, block, offset) == zeros,
                    "空盘抽样包含非零数据，拒绝格式化")
    finally:
        os.close(fd)


def check_fstab(text, disk, target):
    require(text is not None, "缺少 /etc/fstab")
    matched = False
    for line in text.splitlines():
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        require(len(fields) >= 3, "无法解析 /etc/fstab")
        source, mount, kind = fields[:3]
        same_disk = ((source.startswith("/dev/") and Path(source).resolve() == disk.path)
                     or (disk.uuid and source.lower() == "uuid=" + disk.uuid))
        if mount == str(target) or same_disk:
            require(disk.uuid and not matched and mount == str(target)
                    and source == "UUID=" + disk.uuid and kind == "xfs"
                    and len(fields) >= 4 and not {"noauto", "ro", "bind", "rbind"}.intersection(fields[3].split(",")),
                    f"已有 fstab 记录与盘或挂载点冲突 {target}")
            matched = True
        require(target not in Path(mount).parents, f"挂载点下已有 fstab 挂载 {mount}")
    return matched


def inspect(options, *, preview=False, defer_tools=False):
    target = options.path
    trusted(target.parent)
    require(not target.parent.exists() or (target.parent.is_dir() and
            not target.parent.stat().st_mode & 0o077),
            f"请使用独立的私有父目录 {target.parent}（可不存在，已存在时需 root 0700）")
    require(not os.path.lexists(target) or (not target.is_symlink() and target.is_dir()),
            f"挂载点不是常规目录 {target}")
    dev, disk = inspect_device(device_path(options.device))
    if options.confirm:
        require(options.confirm == disk.serial, "确认序列号与数据盘不匹配")
    rows = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    mounts = [r[4] for r in rows if r[2] == disk.number]
    require(not any(target in Path(r[4]).parents or
                    (r[4] == str(target) and r[2] != disk.number) for r in rows),
            "目标路径已有其他挂载")
    require(not any(Path(row.split()[0]).resolve() == disk.path
                    for row in Path("/proc/swaps").read_text().splitlines()[1:] if row.strip()),
            "数据盘正在用于 swap")
    fstab = contents(FSTAB)
    configured = check_fstab(fstab, disk, target)
    print("NFS 数据盘", disk.path, disk.size, "字节，序列号", disk.serial, "挂载点", target, flush=True)
    if disk.uuid or dev["fstype"] or mounts or dev["mountpoint"]:
        require(dev["fstype"] == "xfs" and re.fullmatch(UUID, disk.uuid) and configured
                and mounts == [str(target)] and target.is_mount()
                and read("findmnt", "-nr", "-M", target, "-o", "UUID") == disk.uuid,
                "已有文件系统或挂载。只复用按 UUID 持久挂在指定路径的 XFS，绝不重新格式化")
        return disk, fstab
    require(not target.exists() or not any(target.iterdir()), "目标目录非空，禁止覆盖")
    # Only Jammy's early media check can defer missing binaries. mount() always
    # repeats the complete inspection, including fuser and mkfs -N, before mkfs.
    fuser, mkfs = shutil.which("fuser"), shutil.which("mkfs.xfs")
    require(defer_tools or (mkfs and fuser), "请先安装系统 xfsprogs 和 psmisc")
    if fuser:
        check_blank(disk)
    else:
        check_blank(disk, defer_fuser=True)
    if mkfs:
        run("mkfs.xfs", "-N", "-L", "k8s_nfs", disk.path, stdout=sp.DEVNULL)
    if not (mkfs and fuser):
        print("缺少磁盘工具，先核对 Ubuntu 离线依赖，安装工具后必须重做完整磁盘检查", flush=True)
    print("无签名，抽样为空。确认数据可清除后才传 --format-empty-disk", disk.serial, flush=True)
    require(preview or options.confirm == disk.serial, "新盘需 --format-empty-disk 并填写预检显示的序列号")
    return disk, fstab


def mount(options, expected):
    disk, before = inspect(options)
    require(disk == expected, "数据盘与预检时不一致，停止安装")
    if disk.uuid:
        print("复用已挂载数据盘", disk.uuid, flush=True)
        return disk.uuid
    require(options.confirm == disk.serial, "格式化前再次确认磁盘序列号失败")
    target = options.path
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    trusted(target.parent)
    if not target.exists():
        target.mkdir(mode=0o000)
    # Keep the final identity check next to mkfs. Never pass a link or a force option.
    require(inspect_device(device_path(options.device))[1] == disk, "格式化前数据盘身份已变化")
    run("mkfs.xfs", "-L", "k8s_nfs", disk.path)
    run("udevadm", "settle", "--timeout=30")
    uuid = read("blkid", "-s", "UUID", "-o", "value", disk.path)
    require(re.fullmatch(UUID, uuid) and read("blkid", "-s", "TYPE", "-o", "value", disk.path) == "xfs",
            "创建 XFS 后读取 UUID 失败，停止操作，禁止再次格式化")
    line = f"UUID={uuid} {target} xfs defaults,nofail,nodev,nosuid,x-systemd.device-timeout=60s 0 0\n"
    updated = before + ("" if before.endswith("\n") else "\n") + line
    with tempfile.NamedTemporaryFile(mode="w") as candidate:
        candidate.write(updated)
        candidate.flush()
        run("findmnt", "--verify", "--tab-file", candidate.name)
    write_config(FSTAB, before, updated)
    run("systemctl", "daemon-reload")
    run("mount", target)
    require(read("findmnt", "-nr", "-M", target, "-o", "UUID") == uuid and
            target.stat().st_dev == disk.path.stat().st_rdev, "挂载设备核验失败")
    os.chown(target, 65534, 65534)
    target.chmod(0o711)
    return uuid
