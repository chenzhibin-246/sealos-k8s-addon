"""DEB and RPM delivery layout and pinned profiles for the private run tree."""
from pathlib import Path
import shutil

from offline import NFS_DEB, digest, require, resource

DIRECTORY = "linux-packages"
ARCHIVE = "linux-packages-amd64.tar.gz"
PROFILES = {
    "deb": ("host-packages", "ubuntu\n22.04\nx86_64\n"),
    "rpm": ("host-profiles/rocky-9.0-x86_64/host-packages", "rocky\n9.0\nx86_64\n"),
}
NFS = "tools/" + NFS_DEB
SUPPORT = "tools/ubuntu-nfs"
JAMMY_LOCK = "ubuntu-22.04-nfs.lock"
HELP = f"请提供 {ARCHIVE} 和同名 .sha256，或用 --packages-dir 指定完整的 linux-packages 目录"


def jammy_files():
    """Additional Jammy DEBs, outside the normal node/Worker installation profile."""
    return {path: sha for sha, path in
            (line.split("  ") for line in resource(JAMMY_LOCK).splitlines())}


def extended(pins):
    return {**pins, **{SUPPORT + "/" + Path(path).name: sha for path, sha in jammy_files().items()}}


def layout(pins):
    # Older releases carry the same signed server DEB as a disposable fixture.
    extra = [n for n in pins if n.startswith(SUPPORT + "/")]
    folder = "deb/nfs-server/" if extra else "deb/nfs-check/"
    paths = {folder + NFS_DEB: NFS}
    for name in extra:
        paths[folder + Path(name).name] = name
    for kind, (profile, _) in PROFILES.items():
        for name in pins:
            if name.startswith(profile + "/packages/"):
                require(name.endswith("." + kind), "系统包清单格式错误 " + name)
                paths[kind + "/" + Path(name).name] = name
    return paths


def checksums(pins):
    return "".join(f"{pins[name]}  {path}\n" for path, name in sorted(layout(pins).items()))


def verify_package(path, expected):
    # Recheck metadata with dpkg-deb/rpm on the target before simulating installation.
    with path.open("rb") as src:
        header = src.read(72)
    if path.suffix == ".deb":
        require(header.startswith(b"!<arch>\ndebian-binary   ") and header[66:] == b"\x60\n2.0\n"
                and path.name.endswith(("_amd64.deb", "_all.deb")),
                f"DEB 格式或架构不符 {path.name}，请提供 Ubuntu 22.04 amd64 的原始 DEB")
    else:
        require(header.startswith(b"\xed\xab\xee\xdb") and path.name.endswith((".x86_64.rpm", ".noarch.rpm")),
                f"RPM 格式或架构不符 {path.name}，请提供 Rocky 9.0 x86_64 的原始 RPM")
    require(digest(path) == expected, f"系统包 SHA256 不符 {path.name}，请从可信介质恢复原文件")


def inspect(folder, pins):
    require(folder.is_dir() and folder.resolve() == folder, f"系统依赖目录缺失或含链接 {folder}，" + HELP)
    expected = set(layout(pins)) | {"SHA256SUMS"}
    found = set()
    for path in folder.rglob("*"):
        name = path.relative_to(folder).as_posix()
        require(not path.is_symlink(), f"系统依赖中不允许链接 {name}，" + HELP)
        if path.is_dir():
            require(name in {str(Path(n).parent) for n in expected} | {"deb", "rpm"},
                    f"多余的系统包目录 {name}，" + HELP)
            continue
        require(path.is_file() and name in expected, f"系统包放错目录或文件不在清单中 {name}，" + HELP)
        found.add(name)
    if expected != found:
        missing = sorted(expected - found)
        raise RuntimeError(f"缺少 {len(missing)} 项系统依赖，首项 {missing[0]}，" + HELP)
    manifest = folder / "SHA256SUMS"
    trusted = checksums(pins).encode("ascii")
    require(manifest.stat().st_size == len(trusted) and manifest.read_bytes() == trusted,
            "系统包 SHA256SUMS 与内置清单不符，" + HELP)


def export(kit, folder, pins):
    for name, origin in layout(pins).items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kit / origin, target)
        verify_package(target, pins[origin])
    (folder / "SHA256SUMS").write_text(checksums(pins), encoding="ascii")
    inspect(folder, pins)


def stage(folder, kit, pins):
    from roundtrip import copy_local
    inspect(folder, pins)
    for name, origin in layout(pins).items():
        target = kit / origin
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_local(folder / name, target, 128 * 1024**2)
        verify_package(target, pins[origin])
    # Recreate the original manifest layout used by preflight, add-worker and add-master.
    for profile, identity in PROFILES.values():
        manifest = "".join(f"{pins[n]}  {n[len(profile)+1:]}\n" for n in sorted(pins)
                           if n.startswith(profile + "/") and n != profile + "/SHA256SUMS")
        for name, content in (("HOST-OS.txt", identity), ("SHA256SUMS", manifest)):
            target = kit / profile / name
            with target.open("xb") as out:
                out.write(content.encode("ascii"))
            require(digest(target) == pins[profile + "/" + name], "系统依赖配置与内置清单不符 " + profile)
