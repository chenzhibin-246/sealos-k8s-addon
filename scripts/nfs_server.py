"""Optional permanent NFSv4 server and default NFS CSI class. No network package downloads."""
from contextlib import nullcontext
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess as sp
from typing import Optional

import nfs_disk as disk
import nfs_rpc as rpc
import offline as host
import storage_check
import ubuntu_nfs
from offline import read, require, run

DEFAULT = "storageclass.kubernetes.io/is-default-class"
DRIVER = "nfs.csi.k8s.io"
SHARE = "/data/nfs-data/k8s_data"
EXPORT = Path("/etc/exports.d/k8s-data.exports")
CONF = Path("/etc/nfs.conf")
OVERRIDE = Path("/etc/nfs.conf.d/90-k8s-server.conf")
MOUNTD = Path("/etc/systemd/system/nfs-mountd.service.d/20-k8s-v4-only.conf")
UNIT = Path("/etc/systemd/system/nfs-server.service.d/20-k8s-disk.conf")


@dataclass(frozen=True)
class Options:
    master: str
    server: str
    path: Path
    device: Optional[str]
    confirm: Optional[str]
    name: str
    restart_if_idle: bool = False


def arguments(parser):
    group = parser.add_argument_group("常驻 NFS（可选，默认不操作数据盘或存储类）")
    group.add_argument("--data-disk", help="本机独立整盘，如 /dev/vdb 或 /dev/disk/by-id/…")
    group.add_argument("--nfs-mount-path", "--mount-path", help="本地挂载和导出路径，默认 " + SHARE)
    group.add_argument("--nfs-server-ip", "--nfs-server", type=host.ipv4,
                       help="NFS 私网 IPv4，本机部署默认使用 --master-ip")
    group.add_argument("--format-empty-disk", metavar="SERIAL", help="仅新盘需要，填写只读预检显示的序列号")
    group.add_argument("--storage-class", help="默认存储类名称，默认 nfs-client，不覆盖已有默认类")
    group.add_argument("--external-nfs", action="store_true", help="已有 NFSv4 共享，仅配置存储类，不操作磁盘或服务")


def options(a, parser):
    restart = getattr(a, "restart_nfs_if_idle", False)
    if restart and (a.external_nfs or a.format_empty_disk or not a.data_disk):
        parser.error("--restart-nfs-if-idle 仅限已有本地服务，不能搭配外部共享或格式化")
    params = (a.data_disk, a.nfs_mount_path, a.nfs_server_ip, a.storage_class, a.format_empty_disk)
    if "" in params:
        parser.error("NFS 参数不能为空")
    if not a.external_nfs and all(v is None for v in params):
        if a.action == "setup-nfs":
            parser.error("请提供 --data-disk 或 --external-nfs")
        return None
    if a.action != "setup-nfs" and not a.offline_dir:
        parser.error("单机安装或预检需 --offline-dir，已有集群请用 setup-nfs")
    if a.external_nfs:
        if a.data_disk or a.format_empty_disk or not a.nfs_server_ip or not a.nfs_mount_path:
            parser.error("--external-nfs 仅指定 --nfs-server-ip 和 --nfs-mount-path，不接受磁盘参数")
    elif not a.data_disk:
        parser.error("本机常驻 NFS 需要 --data-disk，已有外部共享请用 --external-nfs")
    if a.data_disk and not re.fullmatch(disk.DEVICE, a.data_disk):
        parser.error("数据盘必须是 /dev/ 下的整盘或 /dev/disk/by-id/ 稳定路径")
    if a.format_empty_disk is not None and not re.fullmatch(disk.SERIAL, a.format_empty_disk):
        parser.error("--format-empty-disk 必须是预检显示的序列号")
    name = a.storage_class or "nfs-client"
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        parser.error("存储类名须为 1 到 63 个小写字母、数字或中划线，首尾不能为中划线")
    path = disk.validate_path(a.nfs_mount_path or SHARE, external=a.external_nfs)
    return Options(a.master_ip, a.nfs_server_ip or a.master_ip, path, a.data_disk, a.format_empty_disk, name, restart)


def storage_class(o):
    params = {"server": o.server, "share": str(o.path), "onDelete": "archive"}
    if o.device:
        # The managed local export has a root-private parent. Never chmod an external share.
        params["mountPermissions"] = "0777"
    return {"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass",
            "metadata": {"name": o.name, "annotations": {DEFAULT: "true"}},
            "provisioner": DRIVER, "parameters": params, "reclaimPolicy": "Delete",
            "volumeBindingMode": "Immediate", "allowVolumeExpansion": True,
            "mountOptions": ["nfsvers=4.1", "proto=tcp", "hard", "nosuid", "nodev"]}


def class_exists(o):
    import cluster as c
    expected = storage_class(o)
    found = False
    for item in c.get("storageclasses")["items"]:
        meta = item["metadata"]
        annotations = meta.get("annotations") or {}
        name = meta["name"]
        if name == o.name:
            require(not meta.get("deletionTimestamp") and annotations.get(DEFAULT) == "true" and
                    all(item.get(k) == v for k, v in expected.items()
                        if k not in ("metadata", "apiVersion", "kind")),
                    f"同名存储类 {name} 与目标配置不同，拒绝覆盖")
            found = True
        elif any(annotations.get(key) == "true" for key in
                 (DEFAULT, "storageclass.beta.kubernetes.io/is-default-class")):
            raise RuntimeError(f"已有其他默认存储类 {name}，拒绝更改")
    if not found:
        claims = c.get("pvc", "-A")["items"]
        require(not any(p["spec"].get("storageClassName") in (None, o.name) and
                        not p["spec"].get("volumeName") for p in claims),
                "存在可能被新存储类接管的未绑定 PVC，请先处理")
        c.kube("create", "--dry-run=server", "-f", "-", input=json.dumps(expected))
    return found


def client_ip(o):
    # A local secondary IP can be both the destination and the source of
    # hostNetwork CSI mounts. Only authorize the route's actual local source.
    route = read("ip", "-4", "route", "get", o.server).split()
    require("src" in route and route.index("src") + 1 < len(route), "无法确认 NFS 本地路由")
    source = route[route.index("src") + 1]
    require(route[0] == "local" and source in (o.master, o.server), "NFS 路由来源不属于此节点")
    return source


def config(o, uuid):
    unit = read("systemd-escape", "--path", "--suffix=mount", o.path)
    return {
        EXPORT: f"{o.path} {client_ip(o)}(rw,sync,secure,root_squash,no_subtree_check,mountpoint)\n",
        OVERRIDE: f"[nfsd]\nhost={o.server}\ntcp=y\nudp=n\nvers3=n\nvers4=y\nvers4.1=y\nvers4.2=y\n",
        MOUNTD: "[Service]\nExecStart=\nExecStart=/usr/sbin/rpc.mountd --no-tcp --no-udp\n",
        UNIT: (f"[Unit]\nRequiresMountsFor={o.path}\nBindsTo={unit}\nAfter={unit}\n"
               f"ConditionPathIsMountPoint={o.path}\n\n[Service]\n"
               f"ExecCondition=/usr/bin/findmnt --noheadings --mountpoint {o.path} "
               f"--source UUID={uuid} --types xfs\n"),
    }


def check_config(o, uuid):
    """Refuse to migrate an unrelated export, service or configuration."""
    for path in (Path("/etc/exports"), *EXPORT.parent.glob("*.exports")):
        if path != EXPORT:
            require(not any(line.partition("#")[0].strip() for line in (disk.contents(path) or "").splitlines()),
                    f"已有其他共享配置 {path}，拒绝修改 NFS 服务")
    disk.contents(CONF)
    files = config(o, uuid)
    for path, expected in files.items():
        require(disk.contents(path) in (None, expected), f"已有不同配置 {path}，拒绝覆盖")
    state = sp.run(["systemctl", "is-active", "nfs-server"], capture_output=True, text=True, timeout=15)
    require((state.returncode, state.stdout.strip()) in
            {(0, "active"), (3, "inactive"), (3, "unknown"), (4, "inactive"), (4, "unknown")},
            "无法确认 NFS 服务状态或已有异常服务")
    active = state.stdout.strip() == "active"
    listeners = read("ss", "-Hlnut", "( sport = :2049 )").splitlines()
    if active or listeners:
        require(active and uuid and all(disk.contents(p) == v for p, v in files.items()),
                "已有其他 NFS 服务或 2049 端口被占用")
        check_server(o)
        require(read("systemctl", "is-enabled", "nfs-server") == "enabled", "已有 NFS 服务未启用开机自启")
    elif uuid and not EXPORT.exists():
        require(not any(o.path.iterdir()), "拒绝导出已有数据的目录")
    return active


def check_server(o):
    sockets = read("ss", "-Hlnut", "( sport = :2049 )").splitlines()
    require(len(sockets) == 1 and len(sockets[0].split()) >= 5 and sockets[0].split()[0] == "tcp"
            and sockets[0].split()[4] == o.server + ":2049", "NFS 未仅监听指定 IPv4 地址")
    exports = read("exportfs", "-v").split()
    require(len(exports) == 2 and exports[0] == str(o.path) and exports[1].startswith(client_ip(o) + "(")
            and {"rw", "sync", "secure", "mountpoint", "root_squash", "no_subtree_check"} <=
            set(exports[1].split("(", 1)[1].rstrip(")").split(",")), "实际导出、访问来源或权限不匹配")
    require("+4.1" in Path("/proc/fs/nfsd/versions").read_text().split(), "未启用 NFSv4.1")


def verify_managed():
    """The local disk guard is installed only for a managed permanent server."""
    if not os.path.lexists(UNIT):
        return
    require(disk.contents(UNIT) and disk.contents(EXPORT) and disk.contents(OVERRIDE),
            "本机常驻 NFS 配置不完整，请用 setup-nfs --check-only 排查")
    run("systemctl", "is-active", "--quiet", "nfs-server", timeout=15)
    server = host.ipv4(read("nfsconf", "--get", "nfsd", "host"))
    rpc.verify(server)


def local_system():
    system = read("sh", "-ec", '. /etc/os-release; printf "%s %s" "$ID" "$VERSION_ID"')
    require(system in ("ubuntu 22.04", "rocky 9.0"),
            "本地自动部署 NFS Server 需要 Ubuntu 22.04 或 Rocky Linux 9.0，已有共享可用 --external-nfs")
    return system


def preflight(o, *, preview, fresh=False):
    if not o.device:
        with socket.create_connection((o.server, 2049), timeout=5):
            print("外部 NFS TCP 2049 可达，未挂载或修改远端共享", flush=True)
        return None
    jammy = local_system() == "ubuntu 22.04"
    addresses = read("ip", "-4", "-o", "addr", "show", "scope", "global")
    require(re.search(r"\binet " + re.escape(o.server) + "/", addresses),
            "NFS 服务地址不在本机网卡，远端现有共享请用 --external-nfs")
    tools = "systemd-escape lsblk blkid wipefs findmnt mount udevadm modprobe systemctl ss"
    if jammy:
        tools += " dpkg dpkg-query dpkg-deb apt-get"
    if not fresh:
        tools += " rpc.nfsd rpc.mountd exportfs nfsconf rpcinfo"
    for cmd in tools.split():
        require(shutil.which(cmd), f"缺少 {cmd}，请核对系统工具、NFS 服务包和 xfsprogs")
    run("modprobe", "-n", "nfsd")
    if jammy:
        run("modprobe", "-n", "xfs")
    run("findmnt", "--verify")
    device, _ = disk.inspect(o, preview=preview, defer_tools=jammy and fresh)
    active = check_config(o, device.uuid)
    if not fresh:
        # A bare machine may not have the offline NFS packages yet.
        if jammy:
            require(read("nfsconf", "--get", "general", "pipefs-directory") == str(rpc.PIPE),
                    "Ubuntu RPC 挂载路径与系统配置不一致，拒绝覆盖")
        rpc.plan(active)
        if o.restart_if_idle:
            require(active and device.uuid, "--restart-nfs-if-idle 需要已挂载的本地数据盘和运行中的托管服务")
    return device


def check_idle(o, device, uid):
    """Repeat the read-only plan under the setup lock just before a restart."""
    import cluster as c
    current, nodes = c.guard(o.master)
    require(current == uid and set(nodes) == {o.master}, "集群或节点清单变化，拒绝重启")
    require(device.uuid and disk.inspect(o)[0] == device and check_config(o, device.uuid),
            "磁盘身份或 NFS 服务变化，拒绝重启")
    require(class_exists(o), "未找到匹配的默认 StorageClass，拒绝重启")
    require(not c.get("pv")["items"] and not c.get("pvc", "-A")["items"],
            "仍有 PV 或 PVC，拒绝重启")
    require(not any(o.path.iterdir()), "共享目录非空，拒绝重启")
    rpc.require_idle()
    print("NFS 空闲检查通过，无 PV/PVC、目录数据、客户端、挂载和 2049 已建立连接", flush=True)


def configure_server(o, device, uid):
    if check_config(o, device.uuid):
        rpc.prepare()
        restarted = False
        if o.restart_if_idle and rpc.missing_pipe():
            require(not set(rpc.pending()).difference({rpc.IDMAP}), "NFS 跟踪服务未就绪，拒绝重启")
            check_idle(o, device, uid)
            restarted = rpc.missing_pipe()
        if restarted:
            print("显式允许且缺少跟踪管道，仅重启空闲的 nfs-server 一次", flush=True)
            run("systemctl", "try-restart", "nfs-server.service", timeout=120)
            require(check_config(o, device.uuid), "重启后 NFS 未恢复")
        rpc.finish(o.server)
        print("复用数据盘和原配置，NFS 主服务" + ("已重启" if restarted else "未重启"), flush=True)
        return device.uuid
    require(not o.restart_if_idle, "原有 NFS 主服务已停止，拒绝重新配置")
    uuid = disk.mount(o, device)
    if device.uuid:
        require(not any(o.path.iterdir()) or EXPORT.exists(), "目录在检查后新增数据，停止导出")
        if not EXPORT.exists():
            os.chown(o.path, 65534, 65534)
            o.path.chmod(0o711)
    # Rocky 9.0's nfs-utils also parses rdma=n as a port name. Disable only
    # the shipped setting in [nfsd], keeping all other sections and a backup.
    before = disk.contents(CONF)
    if before and local_system() == "rocky 9.0":
        updated = re.sub(r"(?m)^(\[nfsd\]\n(?:[^\[\n][^\n]*\n|\n)*?)rdma=y$", r"\1#rdma=y", before)
        disk.write_config(CONF, before, updated)
    for path, expected in config(o, uuid).items():
        current = disk.contents(path)
        require(current in (None, expected), f"配置发生变化 {path}")
        disk.write_config(path, current, expected)
    require(read("nfsconf", "--get", "nfsd", "host") == o.server and
            read("nfsconf", "--get", "nfsd", "vers3") == "n", "NFS 配置未生效")
    run("systemctl", "daemon-reload")
    rpc.prepare()
    run("systemctl", "enable", "--now", "nfs-server")
    run("systemctl", "is-active", "nfs-server")
    run("systemctl", "is-enabled", "nfs-server")
    check_server(o)
    rpc.finish(o.server)
    return uuid


def setup(o, *, preview=False, verify_rw=False, expected=None, cluster_uid=None, base=None):
    """Serialize standalone and post-install setup against cluster mutations."""
    import cluster as c
    with (nullcontext() if preview else open("/run/sealos-k8s-addon.lock", "a")) as lock:
        if not preview:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        uid, nodes = c.guard(o.master, base)
        require(not cluster_uid or uid == cluster_uid, "安装后集群 UID 已变化")
        require(not list(host.STATE.glob("*.pending.json")) and not c.reset.JOURNAL.exists(),
                "有未完成的集群操作，先恢复原任务")
        require(not o.device or set(nodes) == {o.master}, "本地 NFS 仅用于单机集群，不会自动放行其他节点")
        require(all(n["ready"] for n in nodes.values()) and c.components(nodes),
                "请先检查节点、NFS CSI 驱动与各组件状态")
        existing = class_exists(o)
        require(not o.restart_if_idle or existing, "--restart-nfs-if-idle 需要已有的匹配存储类")
        jammy = bool(o.device) and local_system() == "ubuntu 22.04"
        device = preflight(o, preview=preview, fresh=jammy)
        require(expected is None or device == expected, "数据盘与安装前检查不一致")
        if jammy:
            if o.restart_if_idle:
                require(device.uuid and check_config(o, device.uuid), "只允许重启已有的托管 NFS 服务")
            kit = base.parent if base else host.KIT
            pending = ubuntu_nfs.provision(kit, preview=preview)
            if not (preview and pending):
                require(preflight(o, preview=preview) == device, "离线安装后数据盘身份变化")
        details = {"NFS 共享": f"{o.server}:{o.path}", "默认存储类": o.name}
        if device:
            details["NFS 数据盘"] = f"{device.path}，{device.size} 字节"
            if jammy:
                details["Ubuntu NFS 依赖"] = "已验证本机 NFS Server 和磁盘工具" if not preview else "离线计划已核对"
        print(json.dumps(storage_class(o), ensure_ascii=False, indent=2), flush=True)
        if o.restart_if_idle and rpc.missing_pipe():
            check_idle(o, device, uid)
            if preview:
                print("正式执行时若仍缺少 nfsd/cld，将复核空闲状态并重启 NFS 主服务一次", flush=True)
        if preview:
            print("仅预检，未格式化、挂载、启用服务或创建存储类", flush=True)
            return details
        if device:
            details["NFS 磁盘 UUID"] = configure_server(o, device, uid)
        require(c.guard(o.master, base)[0] == uid, "创建存储类前集群 UID 变化")
        if not existing and not class_exists(o):
            c.kube("create", "-f", "-", input=json.dumps(storage_class(o)))
        require(class_exists(o), "未找到目标默认存储类")
        details["存储"] = "NFS CSI 默认存储类配置已核对"
        if o.device and (not existing or not device.uuid or verify_rw):
            storage_check.test(o.master, nodes, o.server, str(o.path), c.CONTROLLER, c.CONFIG,
                               permanent=o.name)
            details["存储"] += "，默认 PVC 动态创建、写入、重挂读取、归档及测试清理通过"
            rpc.verify(o.server)
        if o.device:
            details["NFS 辅助服务"] = "rpc_pipefs、nfs-idmapd、nfsdcld、nfsd/cld 管道和 NFSv4 RPC 通过"
        print(details["存储"], flush=True)
        return details
