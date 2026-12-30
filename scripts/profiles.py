"""Match OS, version and architecture exactly, including in a mixed batch."""
from pathlib import Path
import re
import shutil

from offline import require, verify_files


def profile(lines):
    fields = lines.splitlines()
    require(len(fields) == 3 and fields[2] == "x86_64" and
            all(re.fullmatch(r"[a-z0-9][a-z0-9._-]*", f) for f in fields),
            "系统指纹需要 ID、VERSION_ID 和 x86_64 三行")
    return "-".join(fields)


def copy_profile(src, dest):
    files = verify_files(src, host=True)
    key = profile((src / "HOST-OS.txt").read_text())
    target = dest / key / "host-packages"
    (target / "packages").mkdir(parents=True)
    for name in files + ["SHA256SUMS"]:
        shutil.copyfile(src / name, target / name)


def select(kit, fingerprint):
    key = profile(fingerprint)
    primary = kit / "host-packages"
    extra = kit / "host-profiles" / key / "host-packages"
    folder = primary if profile((primary / "HOST-OS.txt").read_text()) == key else extra
    require(folder.resolve() == folder and folder.is_dir(), f"离线包缺少匹配的系统依赖 {key}")
    files = verify_files(folder, host=True)
    require(profile((folder / "HOST-OS.txt").read_text()) == key, "系统依赖目录与清单不匹配")
    suffix = {"ubuntu": ".deb", "rocky": ".rpm"}.get(fingerprint.splitlines()[0])
    if suffix:
        require(all(n == "HOST-OS.txt" or n.endswith(suffix) for n in files), "系统包格式不匹配")
    print("选用离线依赖", key, len(files) - 1, "个软件包", flush=True)
    return folder.parent, [str(Path("host-packages") / n) for n in files + ["SHA256SUMS"]]


def set_primary(kit, fingerprint):
    """Choose the local OS in a newly staged kit, before recording its manifest."""
    root, _ = select(kit, fingerprint)
    if root == kit:
        return
    primary = kit / "host-packages"
    previous = (primary / "HOST-OS.txt").read_text()
    select(kit, previous)
    secondary = kit / "host-profiles" / profile(previous)
    secondary.mkdir(mode=0o700)
    primary.rename(secondary / "host-packages")
    (root / "host-packages").rename(primary)
    root.rmdir()
    require(select(kit, previous)[0] == secondary, "备用系统依赖未保留")
