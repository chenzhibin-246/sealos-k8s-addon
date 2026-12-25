#!/usr/bin/env python3
"""在备料机组装离线包。只有显式指定 --download 才允许下载。"""
import argparse
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import urllib.request

import k9s_tool
import official
import profiles
import singlefile
from offline import NFS_DEB, NFS_SHA, digest, require, verify_files

ROOT = Path(__file__).resolve().parents[1]
RELEASE = "sealos-k8s-offline-amd64.tar.gz"
RELEASE_SHA = "63bec21aa10361f314e9a3dd084190dd82ebc933eaac9e1601fc185aabf4f0bc"
# Jammy amd64, SHA256 and Filename from the target Ubuntu APT indexes.
PACKAGES = {
    "c/conntrack-tools/conntrack_1.4.6-2build2_amd64.deb":
        "5a1cde0f56b3e5ccbf10b54cfec180abde8221a64eb703e2338241655d6cfe4a",
    "s/socat/socat_1.7.4.1-3ubuntu4_amd64.deb":
        "aec6c231f65564cb75c9c2e5c3ce0739482688f373f141471ecf9276fc03df67",
    "k/keyutils/keyutils_1.6.1-2ubuntu3_amd64.deb":
        "39da334791f57894fa13f680470e048383074b6c02aeb58e206033c5a3d0e925",
    "r/rpcbind/rpcbind_1.2.6-2build1_amd64.deb":
        "40f5113c7d8711c2ac8ad50ffee7fa0890731e22da0a99bee3fbc6cdd1f451ac",
    "n/nfs-utils/nfs-common_2.6.1-1ubuntu1.2_amd64.deb":
        "100a6adfb980ffbfacf2318ecb56421b6299e3da64eb9cbd4c2f5e73aa9588c3",
    "n/nfs-utils/libnfsidmap1_2.6.1-1ubuntu1.2_amd64.deb":
        "974f22937a4a032fc59deaf68770c9e9c99bd107ada8677da9f2b8d24c0601c9",
}


def fetch(url, target, expected, download):
    if not target.exists():
        require(download, f"缺少 {target}，请提供本地文件或在备料机显式使用 --download")
        print("下载", url, flush=True)
        with urllib.request.urlopen(url, timeout=120) as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
    require(digest(target) == expected, f"校验失败 {target}")


def prepare_k9s(dest, archive, download):
    dest.mkdir(parents=True)
    target = dest / k9s_tool.FILENAME
    if archive is not None:
        k9s_tool.check_archive(archive)
        shutil.copyfile(archive, target)
    fetch(k9s_tool.URL, target, k9s_tool.ARCHIVE_SHA, download)


def prepare_nfs(dest, args):
    # Do not put this server package in the node installation manifest.
    target = dest / NFS_DEB
    source = args.nfs_deb or next((p for p in args.debs.glob("nfs-kernel-server*.deb")
                                   if p.is_file() and digest(p) == NFS_SHA), None)
    if source is not None:
        require(source.is_file() and digest(source) == NFS_SHA, "NFS 验收工具摘要错误")
        shutil.copyfile(source, target)
    fetch(args.mirror.rstrip("/") + "/pool/main/n/nfs-utils/" + NFS_DEB,
          target, NFS_SHA, args.download)


def prepare_packages(dest, args):
    packages = dest / "packages"
    packages.mkdir(parents=True)
    if args.host_packages:
        # Support additional transitive dependencies on other base images.
        src = args.host_packages.resolve()
        files = verify_files(src, host=True)
        for name in files + ["SHA256SUMS"]:
            shutil.copyfile(src / name, dest / name)
        return
    (dest / "HOST-OS.txt").write_text("ubuntu\n22.04\nx86_64\n")
    by_hash = {digest(p): p for p in args.debs.glob("*.deb")}
    for path, sha in PACKAGES.items():
        target = packages / Path(path).name
        if sha in by_hash:
            shutil.copyfile(by_hash[sha], target)
        fetch(args.mirror.rstrip("/") + "/pool/main/" + path, target, sha, args.download)
    files = [dest / "HOST-OS.txt", *sorted(packages.iterdir())]
    (dest / "SHA256SUMS").write_text("".join(
        f"{digest(p)}  {p.relative_to(dest)}\n" for p in files))


def extra_packages(kit, args):
    dest = kit / "host-profiles"
    primary = profiles.profile((kit / "host-packages/HOST-OS.txt").read_text())
    for source in args.extra_host_packages:
        require(profiles.profile((source / "HOST-OS.txt").read_text()) != primary,
                "同一系统不能有两套依赖")
        profiles.copy_profile(source.resolve(), dest)
    key = "rocky-9.0-x86_64"
    if primary == key or (dest / key).exists() or not (args.rpms or args.download):
        return
    folder = dest / key / "host-packages"
    (folder / "packages").mkdir(parents=True)
    os_file = folder / "HOST-OS.txt"
    os_file.write_text("rocky\n9.0\nx86_64\n")
    manifest = [f"{digest(os_file)}  HOST-OS.txt"]
    lock = ROOT / "scripts" / (key + ".lock")
    for line in lock.read_text().splitlines():
        sha, path = line.split("  ")
        target = folder / "packages" / Path(path).name
        if args.rpms and (args.rpms / target.name).is_file():
            shutil.copyfile(args.rpms / target.name, target)
        fetch(args.rocky_mirror.rstrip("/") + "/" + path, target, sha, args.download)
        manifest.append(f"{sha}  packages/{target.name}")
    require(len(manifest) == 18, "Rocky 锁定清单不完整")
    (folder / "SHA256SUMS").write_text("\n".join(manifest) + "\n")
    verify_files(folder, host=True)


def normalize(info):
    info.uid = info.gid = info.mtime = 0
    info.uname = info.gname = "root"
    info.mode = 0o755 if info.isdir() else 0o644
    return info


def build(args):
    require(not ((args.overlay or args.addons_from) and args.sealos_archive),
            "更换 Sealos 必须构建完整包，增量包和组件包不包含基础 CLI")
    profile = singlefile.base_profile(args.sealos_archive, args.sealos_sha256)
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    require(not output.exists(), f"目标已存在 {output}")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        kit = Path(tmp) / "sealos-kit"
        kit.mkdir()
        if args.addons_from:
            official.extract_addons(Path(os.path.abspath(args.addons_from)), kit)
        else:
            (kit / "k8s.py").write_bytes(singlefile.render(profile))
            shutil.copyfile(ROOT / "README.md", kit / "README.md")
            prepare_k9s(kit / "tools", args.k9s_archive, args.download)
            prepare_nfs(kit / "tools", args)
            prepare_packages(kit / "host-packages", args)
            verify_files(kit / "host-packages", host=True)
            extra_packages(kit, args)
        base = kit / "sealos-k8s-offline"
        if args.base_dir:
            for name in verify_files(args.base_dir) + ["SHA256SUMS"]:
                (base / name).parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(args.base_dir / name, base / name)
        elif not (args.overlay or args.addons_from):
            release = args.release or Path(RELEASE)
            require(release.is_file() and digest(release) == RELEASE_SHA,
                    "需要已核验的 v1.0.0 tar.gz，或通过 --base-dir 指定解包目录")
            with tarfile.open(release, "r:gz") as archive:
                for item in archive:
                    p = Path(item.name)
                    require(p.parts and p.parts[0] == "sealos-k8s-offline" and
                            ".." not in p.parts and (item.isfile() or item.isdir()),
                            f"拒绝解包 {p}")
                    if item.isfile():
                        (kit / p).parent.mkdir(exist_ok=True, parents=True)
                        with archive.extractfile(item) as src, (kit / p).open("xb") as dst:
                            shutil.copyfileobj(src, dst)
        if not (args.overlay or args.addons_from):
            singlefile.stage_base(base, profile, args.sealos_archive)
        # The images are already compressed. Store once without recompression.
        with tarfile.open(Path(tmp) / "kit.tar", "w") as out:
            out.add(kit, arcname=kit.name, filter=normalize)
        os.replace(Path(tmp) / "kit.tar", output)
    checksum = digest(output) + "  " + output.name + "\n"
    Path(str(output) + ".sha256").write_text(checksum)
    print(checksum, end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    singlefile.add_sealos_options(parser)
    parser.add_argument("--download", action="store_true")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--release", type=Path, help="本地 v1.0.0 tar.gz")
    source.add_argument("--base-dir", type=Path, help="已解包的 v1.0.0 根目录")
    source.add_argument("--overlay", action="store_true", help="打包脚本、文档、K9s 和系统依赖，集群扩容需配合原包")
    source.add_argument("--addons-from", type=Path, help="从已发布完整包提取受信组件，供 fresh --offline-dir 复用")
    parser.add_argument("--k9s-archive", type=Path, help="本地 K9s Linux amd64 官方 tar.gz")
    parser.add_argument("--nfs-deb", type=Path, help="固定版本的 Jammy amd64 NFS 验收工具")
    parser.add_argument("--debs", type=Path, default=Path("debs"), help="六个 Jammy 包的缓存目录")
    parser.add_argument("--host-packages", type=Path, help="替换默认系统依赖，包含完整校验清单")
    parser.add_argument("--rpms", type=Path, help="Rocky 9.0 锁定 RPM 缓存目录")
    parser.add_argument("--rocky-mirror", default="https://dl.rockylinux.org")
    parser.add_argument("--extra-host-packages", type=Path, action="append", default=[],
                        help="额外发行版的完整系统依赖目录，可重复")
    parser.add_argument("--mirror", default="https://archive.ubuntu.com/ubuntu")
    parser.add_argument("-o", "--output", type=Path)
    try:
        args = parser.parse_args()
        if args.output is None and args.addons_from:
            args.output = Path(official.ADDONS)
        if args.output is None:
            args.output = Path("sealos-overlay-amd64.tar" if args.overlay else "sealos-kit-amd64.tar")
        build(args)
    except (OSError, RuntimeError, tarfile.TarError, ValueError) as exc:
        parser.exit(1, f"打包失败 {exc}\n")
