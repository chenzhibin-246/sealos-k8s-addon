"""Install a pinned Jammy NFS server only on an explicitly selected local Master."""
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import shutil
import tempfile

import linux_packages as packages
import nfs_disk as disk
import offline as host
import official
from offline import read, require, run

# Only these missing client dependencies can enter the normal node workflow.
CLIENT = frozenset(("libdevmapper1.02.1", "libevent-core-2.1-7", "libkeyutils1", "libldap-2.5-0",
                    "libmnl0", "libnetfilter-conntrack3", "libnfnetlink0", "libtirpc-common",
                    "libtirpc3", "libwrap0", "ucf"))
SERVER = "nfs-kernel-server"
POLICY = Path("/usr/sbin/policy-rc.d")
# Both invoke-rc.d and deb-systemd-invoke are called by the server postinst.
# Block just those starts until the guarded disk/export and v4-only config exist.
POLICY_TEXT = """#!/bin/sh
for name in "$@"; do
    case "${name%.service}" in
        nfs-server|nfs-kernel-server|nfs-blkmap|nfsdcld|nfs-mountd|nfs-idmapd) exit 101 ;;
    esac
done
exit 0
"""


def installed():
    require(read("dpkg", "--print-architecture") == "amd64", "本机 NFS 需要 Ubuntu 22.04 amd64")
    rows = read("dpkg-query", "-W", "-f=${Package} ${Architecture} ${db:Status-Abbrev} ${Version}\\n")
    result = {}
    for line in rows.splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[1] in ("amd64", "all") and fields[2] in ("ii", "hi"):
            result[fields[0]] = fields[3]
    return result


def package(kit, name, sha):
    path = kit / name
    require(path.is_file() and path.resolve() == path, f"缺少可信的 Ubuntu 离线依赖 {name}")
    packages.verify_package(path, sha)
    fields = read("dpkg-deb", "--show", "--showformat=${Package} ${Version} ${Architecture}", path).split()
    require(len(fields) == 3 and fields[2] in ("amd64", "all") and
            path.name == f"{fields[0]}_{fields[1].split(':')[-1]}_{fields[2]}.deb",
            f"DEB 包名、版本或架构不匹配 {path.name}")
    return path


def libraries(kit, have, *, client):
    if not (kit / packages.SUPPORT).is_dir():
        return []
    selected = []
    for name, sha in packages.extended({}).items():
        key = Path(name).name.split("_")[0]
        if (key in CLIENT) == client and key not in have:
            selected.append(package(kit, name, sha))
    return selected


@contextmanager
def block_autostart():
    """Never replace a site policy, even across a concurrent change."""
    disk.trusted(POLICY.parent)
    with tempfile.TemporaryDirectory(prefix=".sealos-nfs-", dir=POLICY.parent) as temp:
        script = Path(temp) / "policy"
        script.write_text(POLICY_TEXT)
        script.chmod(0o755)
        os.link(script, POLICY)  # atomic no-replace, fully written before activation
        try:
            yield
        finally:
            require(os.path.samestat(script.stat(), POLICY.lstat()) and script.read_text() == POLICY_TEXT,
                    f"临时策略在安装期间发生变化，请检查 {POLICY}")
            POLICY.unlink()


@contextmanager
def source(kit):
    """The single-file setup command can also consume adjacent Linux media."""
    if (kit / packages.NFS).is_file():
        yield kit
        return
    archive = kit / packages.ARCHIVE
    require(archive.is_file(), f"请将 {packages.ARCHIVE} 和同名 .sha256 放在 k8s.py 旁，或使用正式的 sealos-kit")
    with tempfile.TemporaryDirectory(prefix="sealos-nfs-") as tmp:
        folder = Path(tmp).resolve()
        official.stage_packages(archive, folder)
        yield folder


def plan(kit, have, *, fresh):
    debs = []
    if fresh:
        for name, sha in official.addons().items():
            if name.startswith("host-packages/packages/") and name.endswith(".deb"):
                debs.append(package(kit, name, sha))
    debs += libraries(kit, have, client=True) + libraries(kit, have, client=False)
    if SERVER not in have:
        require(not os.path.lexists(POLICY), f"已有 {POLICY}，请由管理员按现有策略预装 nfs-kernel-server")
        debs.append(package(kit, packages.NFS, host.NFS_SHA))
    names = {p.name.split("_")[0] for p in debs}
    for tool, pkg in (("fuser", "psmisc"), ("mkfs.xfs", "xfsprogs")):
        require(shutil.which(tool) or pkg in names,
                f"缺少 {tool}，请换用补齐 {pkg} 的 Ubuntu NFS 离线依赖分包")
    if debs:
        pending = host.deb_preview(debs)
        require(all(n.split(":")[0] in names and n.split(":")[0] not in have for n in pending),
                "Ubuntu 本机 NFS 离线事务包含清单外软件或替换已装版本，拒绝继续")
    return debs


def provision(kit, *, preview, fresh=False):
    require(not fresh or preview, "首装依赖阶段仅模拟 Ubuntu NFS 安装")
    have = installed()
    if SERVER in have and not fresh and shutil.which("fuser") and shutil.which("mkfs.xfs"):
        return False
    with source(kit) as folder:
        debs = plan(folder, have, fresh=fresh)
        names = [d.name.split("_")[0] for d in debs]
        print("Ubuntu 本机 NFS 离线依赖", " ".join(names) or "已齐备", flush=True)
        if preview or not debs:
            return bool(debs)
        guard = block_autostart() if SERVER in names else nullcontext()
        with host.deb_cache(debs) as env, guard:
            run("apt-get", *host.APT_OFFLINE, "-y", "install", *debs, env=env, timeout=300)
        now = installed()
        require(all(n in now for n in names), "Ubuntu NFS 离线安装未完成，请检查 dpkg --audit")
        run("systemctl", "daemon-reload")
        if SERVER in names:
            require(read("systemctl", "show", "-p", "ActiveState", "--value", "nfs-server") == "inactive"
                    and not read("ss", "-Hlnut", "( sport = :2049 )"), "NFS 软件包安装后意外提前启动")
            print("Ubuntu nfs-kernel-server 已离线安装，配置前未启动或占用 2049", flush=True)
        return True
