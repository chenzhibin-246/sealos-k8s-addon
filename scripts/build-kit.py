#!/usr/bin/env python3
"""在备料机组装离线包。只有显式指定 --download 才允许下载。"""
import argparse
import gzip
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import urllib.request

import k9s_tool
import linux_packages
import official
import profiles
import singlefile
from offline import NFS_DEB, NFS_SHA, digest, require, sealos_entry, verify_files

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
    # Only the opt-in local NFS workflow installs this package.
    target = dest / NFS_DEB
    source = args.nfs_deb or next((p for p in args.debs.glob("nfs-kernel-server*.deb")
                                   if p.is_file() and digest(p) == NFS_SHA), None)
    if source is not None:
        require(source.is_file() and digest(source) == NFS_SHA, "NFS 验收工具摘要错误")
        shutil.copyfile(source, target)
    fetch(args.mirror.rstrip("/") + "/pool/main/n/nfs-utils/" + NFS_DEB,
          target, NFS_SHA, args.download)


def prepare_jammy(kit, args):
    """Keep supplemental packages out of the base Master and Worker profiles."""
    dest = kit / linux_packages.SUPPORT
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    by_hash = {digest(p): p for p in args.debs.glob("*.deb") if p.is_file()}
    for path, sha in linux_packages.jammy_files().items():
        target = dest / Path(path).name
        if not target.exists() and sha in by_hash:
            shutil.copyfile(by_hash[sha], target)
        fetch(args.mirror.rstrip("/") + "/" + path, target, sha, args.download)
        linux_packages.verify_package(target, sha)


def prepare_packages(dest, args):
    packages = dest / "packages"
    packages.mkdir(parents=True)
    if args.host_packages:
        # Import a previously verified host profile. Export checks the pinned package set.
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


def sidecar(path):
    content = digest(path) + "  " + path.name + "\n"
    path.with_name(path.name + ".sha256").write_text(content, encoding="ascii")
    print(content, end="")


def compressed(path, root, names):
    """Stable archive bytes independent of source and build timestamps."""
    with path.open("xb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb",
                                             compresslevel=6, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as out:
            for name in sorted(names):
                out.add(root / name, arcname=root.name + "/" + name, recursive=False, filter=normalize)
    sidecar(path)


def export_linux(kit, dest, pins):
    packages = kit.parent / linux_packages.DIRECTORY
    linux_packages.export(kit, packages, pins)
    compressed(dest / linux_packages.ARCHIVE, packages, [*linux_packages.layout(pins), "SHA256SUMS"])


def export_media(kit, dest, components_only=False):
    """Keep upstream assets byte-identical. Compress components and Linux dependencies separately."""
    dest.mkdir()
    pins = official.addons()
    if (kit / linux_packages.SUPPORT).is_dir():
        pins = linux_packages.extended(pins)
    for name, sha in pins.items():
        source = kit / name
        require(source.is_file() and source.resolve() == source and digest(source) == sha,
                f"缺少或不匹配的交付文件 {name}，请按 addons.lock 补齐组件和 Ubuntu、Rocky 依赖")
    export_linux(kit, dest, pins)
    component = dest / official.COMPONENTS
    compressed(component, kit, official.component_pins())
    if components_only:
        return
    base = kit / official.BASE
    sha, name, version = sealos_entry((base / "SHA256SUMS").read_text())
    images = list((base / "offline-bundle/images").glob("kubernetes-*.tar"))
    require(len(images) == 1, "需提供唯一的 Kubernetes 集群镜像")
    cli, image = dest / Path(name).name, dest / images[0].name
    shutil.copyfile(base / name, cli)
    shutil.copyfile(images[0], image)
    require(digest(cli) == sha and digest(image) == digest(images[0]), "复制官方归档后 SHA256 不符")
    official.check_roles(cli, image, component)
    official.cli_archive(cli)
    target = official.compatibility(version, official.image_archive(image))
    require(image.name == f"kubernetes-{target}.tar", "集群镜像文件名和内部版本不符")
    shutil.copyfile(kit / "k8s.py", dest / "k8s.py")
    for path in (cli, image, dest / "k8s.py"):
        sidecar(path)


def build(args):
    require(not ((args.overlay or args.addons_from or args.linux_from) and args.sealos_archive),
            "增量包和组件包不包含基础 CLI，请单独交付 Sealos 官方安装包")
    # A plain legacy extraction remains reproducible regardless of the contents
    # of ./debs. Only an explicit cache or download opts it into the extra DEBs.
    supplement = not args.addons_from or args.download or args.debs is not None
    if args.debs is None:
        args.debs = Path("debs")
    profile = singlefile.base_profile(args.sealos_archive, args.sealos_sha256)
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    require(not output.exists() and not args.output.is_symlink(), f"目标已存在 {output}")
    if not args.overlay:
        require(not output.name.endswith((".tar", ".tar.gz", ".tgz")), "分包输出为目录，请用 -o 指定新目录")
    else:
        require(output.suffix == ".tar" and not os.path.lexists(str(output) + ".sha256"),
                "增量包请指定新的 .tar 文件名和空闲的校验文件路径")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        kit = Path(tmp) / "sealos-kit"
        kit.mkdir()
        if args.linux_from:
            official.stage_packages(Path(os.path.abspath(args.linux_from)), kit)
            prepare_jammy(kit, args)
            dest = Path(tmp) / "delivery"
            dest.mkdir()
            export_linux(kit, dest, linux_packages.extended(official.addons()))
            os.replace(dest, output)
            return
        if args.addons_from:
            official.extract_addons(Path(os.path.abspath(args.addons_from)), kit)
        else:
            (kit / "k8s.py").write_bytes(singlefile.render(profile))
            shutil.copyfile(ROOT / "README.md", kit / "README.md")
            prepare_k9s(kit / "tools", args.k9s_archive, args.download)
            if args.overlay:
                with tarfile.open(Path(tmp) / "overlay.tar", "w:") as out:
                    out.add(kit, arcname=kit.name, filter=normalize)
                os.replace(Path(tmp) / "overlay.tar", output)
                sidecar(output)
                return
            prepare_nfs(kit / "tools", args)
            prepare_packages(kit / "host-packages", args)
            verify_files(kit / "host-packages", host=True)
            extra_packages(kit, args)
        base = kit / "sealos-k8s-offline"
        if args.base_dir:
            for name in verify_files(args.base_dir) + ["SHA256SUMS"]:
                (base / name).parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(args.base_dir / name, base / name)
        elif not args.addons_from:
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
        if not args.addons_from:
            singlefile.stage_base(base, profile, args.sealos_archive)
        if supplement:
            prepare_jammy(kit, args)
        dest = Path(tmp) / "delivery"
        export_media(kit, dest, components_only=bool(args.addons_from))
        os.replace(dest, output)
    print("分包输出", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    singlefile.add_sealos_options(parser)
    parser.add_argument("--download", action="store_true")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--release", type=Path, help="本地 v1.0.0 tar.gz")
    source.add_argument("--base-dir", type=Path, help="已解包的 v1.0.0 根目录")
    source.add_argument("--overlay", action="store_true", help="仅打包脚本、文档和 K9s，无 Linux 系统包")
    source.add_argument("--addons-from", type=Path, help="从旧版完整包或组件包导出组件和 Linux 依赖两个独立 tar.gz")
    source.add_argument("--linux-from", type=Path, help="从旧版 Linux 分包补齐 Ubuntu 本机 NFS 依赖，仅输出 Linux 分包")
    parser.add_argument("--k9s-archive", type=Path, help="本地 K9s Linux amd64 官方 tar.gz")
    parser.add_argument("--nfs-deb", type=Path, help="固定版本的 Jammy amd64 NFS 服务端和验收工具 DEB")
    parser.add_argument("--debs", type=Path, help="Jammy DEB 缓存目录，默认 debs。旧包提取时显式指定以补齐 NFS 依赖")
    parser.add_argument("--host-packages", type=Path, help="从已核验的 Ubuntu 主机依赖目录复用锁定文件")
    parser.add_argument("--rpms", type=Path, help="Rocky 9.0 锁定 RPM 缓存目录")
    parser.add_argument("--rocky-mirror", default="https://dl.rockylinux.org")
    parser.add_argument("--extra-host-packages", type=Path, action="append", default=[],
                        help="从已核验的 Rocky 主机依赖目录复用锁定文件")
    parser.add_argument("--mirror", default="https://archive.ubuntu.com/ubuntu")
    parser.add_argument("-o", "--output", type=Path, help="新输出目录，仅 --overlay 使用 .tar 文件名")
    try:
        args = parser.parse_args()
        if args.output is None:
            args.output = Path(official.OVERLAY if args.overlay else "sealos-offline-amd64")
        build(args)
    except (OSError, RuntimeError, tarfile.TarError, ValueError) as exc:
        parser.exit(1, f"打包失败 {exc}\n")
