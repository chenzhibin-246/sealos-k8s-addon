"""Offline verification and optional repair of the Rocky 9 release key on fresh hosts."""
from contextlib import closing
from pathlib import Path
import shutil
import tempfile

import offline as host
from offline import read, require, run

# https://rockylinux.org/resources/gpg-key-info  (Rocky Linux 9, not the testing key)
KEY = Path("/etc/pki/rpm-gpg/RPM-GPG-KEY-Rocky-9")
FINGERPRINT = "21CB256AE16FC54C6E652949702D426D350D275D"


def checked_key(folder):
    require(shutil.which("gpg"), "请用 Rocky 9 离线介质补齐 GnuPG 后再试，禁止跳过验签")
    require(KEY.is_file() and KEY.resolve() == KEY and KEY.stat().st_size < 65536 and
            all(p.stat().st_uid == 0 and not p.stat().st_mode & 0o022 for p in (KEY, *KEY.parents)),
            "Rocky 公钥路径、属主或权限异常，请用官方介质恢复 rocky-gpg-keys")
    require(read("rpm", "-q", "--qf", "%{NAME}", "-f", KEY) == "rocky-gpg-keys",
            "Rocky 公钥归属错误，拒绝导入")
    # Validate and import the same root-private snapshot, never a URL or a key from the kit.
    candidate = folder / "vendor.asc"
    candidate.write_bytes(KEY.read_bytes())
    require(not read("rpm", "-V", "rocky-gpg-keys") and candidate.read_bytes() == KEY.read_bytes(),
            "Rocky 公钥文件有差异，请从可信介质恢复 rocky-gpg-keys")
    fields = read("gpg", "--batch", "--no-options", "--homedir", folder, "--with-colons",
                  "--show-keys", candidate).splitlines()
    keys = [row.split(":") for row in fields if row.startswith("pub:")]
    fingerprints = [row.split(":")[9] for row in fields if row.startswith("fpr:")]
    require(len(keys) == 1 and keys[0][1] not in ("r", "e", "d", "i") and fingerprints == [FINGERPRINT],
            "Rocky 9 公钥指纹不符或密钥不可用，拒绝导入，请核对官方发布密钥")
    return candidate


def test_inventory(folder, candidate, pending, snapshot):
    """Prove dependency closure against a private snapshot before touching system trust."""
    import sqlite3
    db = Path(read("rpm", "--eval", "%{_dbpath}")).resolve()
    require(db in (Path("/var/lib/rpm"), Path("/usr/lib/sysimage/rpm"))
            and read("rpm", "--eval", "%{_db_backend}") == "sqlite", "RPM 数据库格式不受支持，停止自动修复")
    mirror = folder / "inventory"
    mirror.mkdir(mode=0o700)
    with closing(sqlite3.connect((db / "rpmdb.sqlite").as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(str(mirror / "rpmdb.sqlite"))) as dest:
        source.backup(dest)
    require(snapshot == host.rpm_inventory("--dbpath", mirror), "系统软件包清单变化，请停止其他事务后重试")
    run("rpmkeys", "--dbpath", mirror, "--import", candidate)
    if pending:
        run("rpm", "--dbpath", mirror, "--test", "-i", *pending)


def repair_key(*, check_only=False):
    require(read("sh", "-ec", '. /etc/os-release; printf "%s %s" "$ID" "$VERSION_ID"') == "rocky 9.0"
            and (host.DEPS / "HOST-OS.txt").read_text().splitlines() == ["rocky", "9.0", "x86_64"],
            "仅允许修复匹配的 Rocky 9.0 x86_64 新机")
    host.verify_files(host.DEPS, host=True)
    packages = sorted((host.DEPS / "packages").glob("*.rpm"))
    require(packages, "没有可验签的 Rocky RPM")
    require("350d275d" not in read("rpm", "-qa", "gpg-pubkey*", "--qf", "%{version}\\n").lower().splitlines(),
            "同名 RPM 密钥已存在但未通过验签，请检查系统信任库")
    with tempfile.TemporaryDirectory(prefix="sealos-vendor-") as tmp:
        root = Path(tmp)
        candidate = checked_key(root)
        db = root / "vendor-only"
        db.mkdir(mode=0o700)
        run("rpm", "--dbpath", db, "--initdb")
        run("rpmkeys", "--dbpath", db, "--import", candidate)

        def verify(path):
            result = read("rpmkeys", "--dbpath", db, "--checksig", path)
            require(result.endswith("digests signatures OK"), f"厂商公钥独立验签失败 {path.name}")

        installed = host.rpm_inventory()
        pending = host.rpm_pending(packages, verify, installed=installed, query_db=db)
        test_inventory(root, candidate, pending, installed)
        require(installed == host.rpm_inventory(), "系统软件包清单变化，请停止其他事务后重试")
        print("Rocky 9 正式公钥", FINGERPRINT, "独立验签通过", len(packages), "个 RPM，事务预演成功", flush=True)
        if check_only:
            print("离线依赖待处理 RPM", ", ".join(p.name for p in pending) or "无", flush=True)
            print("NOKEY 350d275d，预检只使用临时 RPM 库，正式安装复验后才导入系统自带公钥", flush=True)
            return
        run("rpmkeys", "--import", candidate)
        print("已导入 Rocky 9 正式公钥，重新核验系统信任和依赖", flush=True)
