"""离线首装与验收。单机支持 Ubuntu 22.04、Rocky 9.0，双机首装仍使用 Ubuntu Master。"""
import argparse
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import tarfile
import tempfile

import acceptance as checks
import access
import cluster as c
import linux_packages
import nfs_server
import ubuntu_nfs
import offline as host
import official
import profiles
import rejoin
import roundtrip as rt
import split_release
from offline import digest, read, require, run

STAGES = ["preflight", "hosts", "archive", "integrity", "dependencies", "install", "trust",
          "plan", "add-worker", "check", "verify", "components", "nfs", "health", "cleanup"]
OS = ["sh", "-ec", '. /etc/os-release; printf "%s\\n" "$ID" "$VERSION_ID" "$(uname -m)"']
REMOTE_DIR = r"/var/tmp/sealos-fresh\.[a-zA-Z0-9]{10}"


def arguments(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--master-ip", required=True, type=host.ipv4, help="本机私网地址")
    p.add_argument("--worker-ip", required=True, type=host.ipv4, help="新 Worker 私网地址")
    p.add_argument("--bootstrap-key", type=Path, help="新机必填。reset 后省略以使用 --prepare-rejoin 合法凭据")
    p.add_argument("--host-fingerprint", required=True, help="独立核实的 Worker Ed25519 SHA256 指纹")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--archive", type=Path, help="兼容旧版完整包，须有同名 .sha256")
    source.add_argument("--offline-dir", type=Path, help="自动扫描独立的 Sealos、Kubernetes 和组件包")
    separate = p.add_argument_group("直接指定三个独立归档（同时提供，不扫描目录）")
    separate.add_argument("--sealos-tar", type=Path, help="官方 sealos_X.Y.Z_linux_amd64.tar.gz")
    separate.add_argument("--k8s-tar", type=Path, help="Kubernetes OCI 集群镜像 .tar")
    separate.add_argument("--addons-tar", type=Path, help="仅含配套组件的 " + official.COMPONENTS)
    packages = separate.add_mutually_exclusive_group()
    packages.add_argument("--packages-tar", type=Path, help="独立 Linux 依赖包，默认识别 " + linux_packages.ARCHIVE)
    packages.add_argument("--packages-dir", type=Path, help="兼容解压后的 linux-packages 目录（含 deb、rpm）")
    separate.add_argument("--packages-sha256", help="Linux 依赖包的可信 SHA256，可用同名 .sha256 代替")
    separate.add_argument("--addons-sha256", help="组件包的可信 SHA256，可用同名 .sha256 代替")
    separate.add_argument("--sealos-sha256", help="官方 CLI 压缩包的可信 SHA256，可用同名 .sha256 代替")
    separate.add_argument("--k8s-sha256", help="Kubernetes 镜像 tar 的可信 SHA256，可用同名 .sha256 代替")
    source.add_argument("--version", help="隔离前从 GitHub Release 下载，格式 vX.Y.Z")
    source.add_argument("--split-release", help="从 GitHub Release 下载四个分包，Master 无公网时切换 Worker")
    p.add_argument("--release-checksums", type=Path, help="可选，可信分包 SHA256SUMS，未内置的发布版必填")
    p.add_argument("--source-on-worker", action="store_true", help="从 Worker 内网传回本地包或在 Worker 联网备料")
    p.add_argument("--sha256", help="从可信渠道获得的完整包 SHA256")
    p.add_argument("--jobs", type=int, default=8, help="GitHub 分段下载并发数")
    p.add_argument("--check-only", action="store_true", help="只预检，不改系统信任、授权或防火墙，不安装")
    p.add_argument("--isolate", action="store_true", help="正式首装始终隔离公网，无需另加此参数")
    p.add_argument("--run-dir", type=Path, help="全新任务目录，默认位于 /opt/sealos-release")
    a = p.parse_args(argv)
    require(a.master_ip != a.worker_ip, "Master 和 Worker 地址不能相同")
    require((not a.bootstrap_key or a.bootstrap_key.is_absolute())
            and re.fullmatch(r"SHA256:[a-zA-Z0-9/+]{43}", a.host_fingerprint),
            "需要初始密钥绝对路径及独立核实的 Worker Ed25519 SHA256 指纹")
    require(1 <= a.jobs <= 64, "下载并发数必须为 1 到 64")
    paths = (a.sealos_tar, a.k8s_tar, a.addons_tar)
    require(not a.release_checksums or a.split_release, "--release-checksums 仅适用于 --split-release")
    if a.split_release is not None:
        require(not any((*paths, a.packages_tar, a.packages_dir, a.packages_sha256,
                         a.k8s_sha256, a.sealos_sha256, a.addons_sha256, a.sha256)),
                "分包下载不能混用本地归档和单包摘要")
        split_release.pins(a.split_release, a.release_checksums)
    a.archives = None
    if any(paths):
        require(all(paths), "请同时指定 " + official.OPTIONS + "，或仅使用 --offline-dir")
        require(not a.offline_dir and not a.archive and a.version is None,
                "指定三个归档时请移除 --offline-dir、--archive 和 --version")
        a.archives = tuple(Path(os.path.abspath(path)) for path in paths)
        require(len(set(a.archives)) == 3, "三个参数不能指向同一个文件，请分别指定 " + official.OPTIONS)
    a.separate = bool(a.archives or a.offline_dir or a.split_release)
    if a.packages_dir:
        require(a.separate, "--packages-dir 请与三个独立归档或 --offline-dir 配合使用")
        require(not a.packages_sha256 and not a.packages_dir.name.endswith(".tar.gz"),
                "--packages-dir 只接收目录，压缩包请用 --packages-tar")
        a.packages_dir = Path(os.path.abspath(a.packages_dir))
    if a.packages_tar:
        require(a.separate and a.packages_tar.name.endswith(".tar.gz"),
                "--packages-tar 需指定独立的 Linux 依赖 tar.gz，并与三个独立归档或 --offline-dir 配合")
        a.packages_tar = Path(os.path.abspath(a.packages_tar))
        require(a.packages_tar not in (a.archives or ()), "Linux 依赖包不能和其他归档重复")
    for sha in (a.sealos_sha256, a.k8s_sha256, a.addons_sha256, a.packages_sha256):
        require(sha is None or (a.separate and re.fullmatch(official.HEX, sha)),
                "分包摘要须为 64 位小写 SHA256，仅适用于三个独立归档或 --offline-dir")
    if a.separate:
        require(a.sha256 is None and (a.split_release or not a.source_on_worker),
                "分包模式只读取 Master 本地文件，请移除 --sha256 和 --source-on-worker")
        if a.offline_dir:
            a.offline_dir = Path(os.path.abspath(a.offline_dir))
        a.version, a.sha256 = a.split_release or ("指定三个离线包" if a.archives else "官方离线目录"), ""
    elif a.archive or a.version is not None:
        if a.archive:
            official.require_full_name(a.archive)
        require(re.fullmatch("[0-9a-f]{64}", a.sha256 or ""), "必须提供可信的完整包 SHA256")
        if a.archive:
            require(not a.source_on_worker or a.archive.is_absolute(), "Worker 上的归档请使用绝对路径")
            a.archive = Path(os.path.abspath(a.archive))
            require(re.fullmatch(r"[A-Za-z0-9._-]+\.tar", a.archive.name), "请指定 .tar 完整包")
            a.version = "local-" + a.sha256[:12]
        else:
            require(re.fullmatch(r"v\d+\.\d+\.\d+", a.version), "无效的 Release 版本")
    else:
        require(a.check_only and not (a.source_on_worker or a.sha256),
                "正式首装请指定 " + official.OPTIONS + " 或 --offline-dir，旧完整包用 --archive / --version 和 --sha256")
        a.version, a.sha256 = "主机预检", ""
    a.isolate = not a.check_only
    if a.run_dir:
        require(re.fullmatch(r"/[A-Za-z0-9._/-]+", str(a.run_dir)),
                "任务目录请使用不含空格或特殊字符的绝对路径")
    a.nfs_deb = a.nfs_server = a.nfs_share = None
    return a


class Installer(rt.Workflow):
    """Shared private kit, compatibility checks and expandable first control plane."""

    def split_archive(self):
        try:
            self.selection, self.companion = official.stage_inputs(self.a, self.kit)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError, tarfile.TarError) as exc:
            raise RuntimeError("官方包或校验文件无法解析，请检查 Sealos tar.gz 和 .sha256。" + official.OCI_HELP) from exc
        target = self.selection
        print("Sealos", target["cli"], "Kubernetes", target["ref"], flush=True)
        return {"包来源": "分别指定三个归档" if self.a.archives and not self.a.offline_dir else "本地目录自动识别",
                "Sealos 归档 SHA256": target["cli_sha"],
                "Kubernetes 归档 SHA256": target["image_sha"], "集群镜像": target["ref"],
                "兼容性": "linux/amd64，Sealos 与 Kubernetes 版本、rootfs、containerd、OCI 摘要通过"}

    def integrity(self):
        if self.a.separate:
            try:
                packages = official.package_source(self.a, self.companion)
                self.files = official.stage_kit(self.kit, self.selection, self.companion,
                                                explicit=self.a.addons_sha256, packages_dir=packages,
                                                packages_sha256=self.a.packages_sha256,
                                                primary=self.primary if not self.worker else None)
            except (OSError, ValueError, EOFError, tarfile.TarError) as exc:
                raise RuntimeError("配套组件读取失败，请检查磁盘及组件来源。" + official.MEDIA_HELP) from exc
            require(self.files["k8s.py"] == digest(host.ENTRY), "入口变化，请核对 k8s.py 校验文件")
            rt.atomic(self.root / "manifest.json", json.dumps(self.files, indent=2))
            result = {"单文件 SHA256": self.files["k8s.py"],
                      "配套组件": f"内置清单 {len(official.addons())} 个文件 SHA256 均通过"}
            if packages:
                upgraded = (self.kit / linux_packages.SUPPORT).is_dir()
                self.fixture_origin = "Linux 依赖目录，" + ("deb/nfs-server" if upgraded else "deb/nfs-check")
                pins = official.addons()
                paths = linux_packages.layout(linux_packages.extended(pins) if upgraded else pins)
                result["配套组件"] = f"{len(official.component_pins())} 个独立组件文件 SHA256 均通过"
                result["Linux 依赖"] = (f"DEB {sum(n.endswith('.deb') for n in paths)} 个（含独立 NFS 服务包），"
                                      f"RPM {sum(n.endswith('.rpm') for n in paths)} 个，格式和 SHA256 均通过")
        else:
            result = super().integrity()
        require([n for n in self.files if n.endswith(".py")] == ["k8s.py"], "请使用只有 k8s.py 的完整包")
        require(self.files.get("tools/" + host.NFS_DEB) == host.NFS_SHA, "请重新构建含 NFS 验收工具的完整包")
        base = self.kit / "sealos-k8s-offline"
        result["Sealos CLI 目标版本"] = host.sealos_version(base)
        require(profiles.select(self.kit, self.primary)[0] == self.kit, "工作目录中的系统依赖与 Master 不匹配")
        return result

    def command(self, name, argv, cwd=None):
        try:
            if name not in ("install", "add-worker"):
                return super().command(name, argv, cwd)
            # Keep the two mutations independent of the SSH terminal, with no retry or prompt.
            log = self.root / (name + ".log")
            log.touch(mode=0o600, exist_ok=False)
            run("systemd-run", "--wait", "--unit=sealos-" + self.tag + "-" + name,
                "--property=StandardInput=null", "--property=Restart=no", "--property=UMask=0022",
                "--property=StandardOutput=append:" + str(log), "--property=StandardError=inherit",
                "--setenv=DEBIAN_FRONTEND=noninteractive", "--working-directory=" + str(self.kit),
                *argv, stdin=sp.DEVNULL)
            return log.read_text(errors="replace")
        except sp.CalledProcessError as exc:
            note = {"install": "检查集群与 bootstrap.pending.json，按实际状态使用 resume",
                    "add-worker": "检查成员及 add.pending.json，按实际状态使用 finish-add",
                    "worker-dependencies": "检查 RPM 签名、发行版密钥或系统依赖，禁止跳过验签",
                    "master-check": "核对主机工具、Sealos CLI 和离线系统依赖",
                    "download": "核对发布版本、网络连接和可信 SHA256"}.get(name, "核对阶段日志后处理")
            log = self.root / (name + ".log")
            if name == "master-check" and log.is_file():
                detail = next((s for s in log.read_text(errors="replace").splitlines()
                               if s.startswith("操作失败 ") and not host._SENSITIVE.search(s)), "")
                if detail:
                    note = detail[:120] + "。请更换不匹配的文件或修复主机依赖后重试"
            if name == "worker-dependencies" and log.is_file():
                detail = log.read_text(errors="replace")
                if "NOKEY 350d275d" in detail:
                    note = "缺少 Rocky 9 公钥 NOKEY 350d275d。只预检不会导入，正式 fresh 会先独立验签再修复"
            error = RuntimeError(f"{name} 退出码 {exc.returncode}，请查看 {name}.log。{note}")
            error.returncode = exc.returncode
            raise error from exc

    def target_hosts(self, version):
        if version.startswith("v1.35."):
            cmd = ("stat", "-fc", "%T", "/sys/fs/cgroup")
            try:
                systems = [("Master", read(*cmd))]
                if self.worker:
                    systems.append(("Worker", self.remote(*cmd)))
                for role, kind in systems:
                    require(kind == "cgroup2fs",
                            f"{role} 不支持 {version}，请启用统一 cgroup v2，重启后用 stat -fc %T /sys/fs/cgroup 核对")
            except (OSError, sp.SubprocessError) as exc:
                raise RuntimeError("无法检查 cgroup v2，请在目标机核对 stat -fc %T /sys/fs/cgroup 的输出") from exc
            self.report.data["details"]["cgroup"] = "已核对所有目标主机 cgroup v2"

    def master_dependencies(self):
        master_output = self.command("master-check", self.cli("check"))
        if self.a.separate:
            base = self.kit / official.BASE
            version = official.selected(base)["ref"].rsplit(":", 1)[1]
            self.target_hosts(version)
            official.check_charts(base, version)
            self.report.data["details"]["Chart 兼容性"] = f"按 Kubernetes {version} 离线渲染 4 个 Chart 通过"
        return master_output

    def check_cluster(self, joined):
        uid, nodes = c.guard(self.master, self.kit / official.BASE)
        expected = {self.master: (self.first, "master")}
        if joined:
            expected[self.worker] = (self.second, "worker")
        require(set(nodes) == set(expected) and uid == self.uid, "集群身份或成员发生变化")
        for ip, (identity, role) in expected.items():
            n = nodes[ip]
            require(c.match(identity, n) and n["role"] == role and n["ready"],
                    f"{ip} 节点身份或角色不符，或尚未就绪")
        require(nodes[self.master]["uid"] == self.master_uid, "控制面节点 UID 变化")
        if joined and hasattr(self, "worker_uid"):
            require(nodes[self.worker]["uid"] == self.worker_uid, "Worker UID 变化")
        return nodes

    def install_master(self):
        output = self.command("install", self.cli("install"))
        self.uid, nodes = c.guard(self.master, self.kit / official.BASE)
        self.master_uid = nodes[self.master]["uid"]
        self.check_cluster(False)
        result = {"新集群 UID": self.uid, "Master UID": self.master_uid,
                  "首装网络请求": rt.network_result(output, 6)}
        if "已导入 Rocky 9 正式公钥" in output:
            result["Rocky 公钥"] = "复核后已导入系统自带发行公钥，系统验签和离线 DNF 测试事务通过"
        return result


class Fresh(Installer):
    """No path to remove, reset or reinstall. Use the initial SSH identity until cleanup."""

    def __init__(self, a, report):
        super().__init__(a, report)
        self.pin = self.root / "worker.known_hosts"
        self.stage_dir = None
        self.downloaded = False
        self.bridge = None
        self.report.data["mode"] = "fresh-check" if a.check_only else "fresh-install"

    def initial(self, ip, argv):
        require(ip == self.worker and self.pin.is_file(), "初始 SSH 目标不匹配")
        cmd = c.ssh(ip, argv)
        cmd[cmd.index("-i") + 1] = str(self.a.bootstrap_key)
        cmd[1:1] = ["-F", "/dev/null", "-o", "IdentityAgent=none", "-o", "HostKeyAlgorithms=ssh-ed25519",
                    "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UserKnownHostsFile=" + str(self.pin)]
        return cmd

    def guard_ssh(self, ip, cmd, action):
        return self.initial(ip, cmd)

    def remote(self, *argv, timeout=40):
        return read(*self.initial(self.worker, argv), stdin=sp.DEVNULL, timeout=timeout)

    def connect(self):
        require(host.ENTRY and host.ENTRY.is_file(), "请用经过校验的单文件 k8s.py 执行 fresh")
        self.first = host.fresh_identity(self.master)
        self.primary = read(*OS)
        require(self.primary == "ubuntu\n22.04\nx86_64", "首装控制面须为 Ubuntu 22.04 x86_64，请核对角色")
        require(not c.reset.JOURNAL.exists(), "有未清理的 reset 任务，拒绝首装")
        self.bridge = rejoin.for_fresh(self.master, self.worker, self.a.bootstrap_key)
        if self.bridge:
            self.a.bootstrap_key = rejoin.location(self.worker) / "identity"
        scanned = access.verified_host(self.worker, self.a.bootstrap_key, self.a.host_fingerprint)
        trust = host.KEY.parent / "known_hosts"
        local = Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()
        require(len(local) >= 2 and local[0] == "ssh-ed25519", "请检查本机 Ed25519 主机公钥")
        access.already_known(trust, self.master, self.master + " " + " ".join(local[:2]))
        access.already_known(trust, self.worker, scanned)
        with self.pin.open("x") as out:
            print(scanned, file=out)
        require(self.remote("id", "-u") == "0", "请核对 Worker root 登录权限")
        self.secondary = self.remote(*OS)
        require(self.secondary in (self.primary, "rocky\n9.0\nx86_64"),
                "Worker 需要 Rocky 9.0 或 Ubuntu 22.04 x86_64，请核对系统和离线包")
        folder = self.remote("mktemp", "-d", "/var/tmp/sealos-fresh.XXXXXXXXXX")
        require(re.fullmatch(REMOTE_DIR, folder), "Worker 临时目录异常")
        self.stage_dir = Path(folder)
        self.entry = self.stage_dir / "k8s.py"
        # Transfer only this verified entry. No network-facing file server, agent or key forwarding.
        with host.ENTRY.open("rb") as source:
            run(*self.initial(self.worker, ["sh", "-ec", 'umask 077; set -C; cat > "$1"', "sh", self.entry]),
                stdin=source, timeout=40)
        require(self.remote("sha256sum", self.entry).split()[0] == digest(host.ENTRY), "Worker 入口摘要错误")
        self.second = self.worker_identity()
        if self.bridge:
            require(self.second["machine"] == self.bridge["machine"], "重加凭据与 Worker 身份不符")
        require(self.first["name"] != self.second["name"] and self.first["machine"] != self.second["machine"],
                "两机 hostname 或 machine-id 重复，请为克隆主机设置独立身份")

    def worker_identity(self):
        try:
            output = read(*self.initial(self.worker, ["python3", "-I", "-B", self.entry, "_join", "fresh-id",
                                                      self.worker, self.master]),
                          stdin=sp.DEVNULL, stderr=sp.PIPE, timeout=90)
            data = json.loads(output)
        except sp.CalledProcessError as exc:
            reason = next((line for line in (exc.stderr or "").splitlines()
                           if line.startswith("新节点操作失败 ") and not host._SENSITIVE.search(line)), "")
            raise RuntimeError("Worker 空机检查失败。" + (reason[:140] or "请检查 SSH、Python 3.9+ 与系统工具")) from exc
        except (ValueError, sp.TimeoutExpired) as exc:
            raise RuntimeError("Worker 身份采集失败，请检查 SSH、Python 版本和登录输出") from exc
        require(data["ip"] == self.worker and re.fullmatch("[0-9a-f]{32}", data["machine"]),
                "Worker IP 或 machine-id 无效")
        return data

    def copy_from_worker(self, src):
        # Only stream bounded regular files through the pinned, non-interactive connection.
        sender = split_release.SENDER
        for ext, limit in ((".sha256", 1024), ("", 2**31)):
            target = self.root / (rt.ARCHIVE + ext)
            cmd = self.initial(self.worker, ["python3", "-I", "-B", "-c", sender, str(src) + ext, limit])
            with target.open("xb") as out:
                run(*cmd, stdin=sp.DEVNULL, stdout=out, timeout=1200)
            if ext:
                require(target.read_text("ascii").split() == [self.a.sha256, src.name],
                        "Worker 校验文件与可信摘要不符")
                target.write_text(f"{self.a.sha256}  {rt.ARCHIVE}\n")
            else:
                require(digest(target) == self.a.sha256, "Worker 内网传输归档摘要不符")

    def fetch(self):
        # The only online operation. Complete it before applying either guard.
        if self.a.source_on_worker:
            cmd = ["sh", "-ec", 'cd "$1"; shift; exec "$@"', "sh", self.stage_dir,
                   "python3", "-I", "-B", "-u", self.entry, "download", "--version", self.a.version,
                   "--sha256", self.a.sha256, "--jobs", self.a.jobs]
            self.command("download", self.initial(self.worker, cmd))
            self.copy_from_worker(self.stage_dir / rt.ARCHIVE)
            self.report.data["details"]["下载"] = "Worker 从 GitHub Release 下载，私网 SSH 回传并校验"
        else:
            self.report.data["details"].update(super().download())
        self.downloaded = True
        self.a.archive = self.root / rt.ARCHIVE

    def begin(self):
        try:
            if self.a.archives:
                official.check_roles(*self.a.archives)
                official.check_packages(official.package_source(self.a, self.a.archives[2]), self.a.packages_sha256)
            self.connect()
            if self.a.sha256 or self.a.separate:
                require(shutil.disk_usage(self.root).free >= 5 * 1024**3, "离线包工作区至少需要 5 GiB 空闲")
            if self.a.sha256 and not self.a.archive:
                self.fetch()
            if self.a.split_release and not self.a.offline_dir:
                self.report.data["details"].update(split_release.download(self.a, self.root, self.initial))
            if self.guards:
                self.probe()
                return
            for ip in (self.master, self.worker):
                self.guard(ip, "check" if self.local_media else "check-local")
            if self.a.isolate:
                self.enable_guards()
                self.report.data["details"]["隔离开始"] = rt.now() + " 两端公网出口已阻断，保留内网和管理应答"
        except (OSError, sp.SubprocessError) as exc:
            raise RuntimeError("首装准备失败，请核对两机 SSH、初始密钥、系统工具、包来源和 egress.log / download.log") from exc

    def preflight(self):
        require(host.fresh_identity(self.master) == self.first and self.worker_identity() == self.second,
                "主机身份或空机状态变化，拒绝继续")
        return {"空机核验": "两端无集群和运行时，IP、hostname、machine-id 唯一",
                "系统": profiles.profile(self.primary) + " / " + profiles.profile(self.secondary)}

    def hosts(self):
        result, errors = {}, []
        with (self.root / "hosts.log").open("x") as log:
            for ip, role in ((self.master, "master"), (self.worker, "worker")):
                try:
                    result[role + " 部署条件"] = c.check_host(
                        ip, role, remote_host=ip == self.worker, log=log, transport=self.initial,
                        strict=self.a.separate)
                except RuntimeError as exc:
                    errors.append(str(exc))
        require(not errors, "、".join(errors) + "。请按 hosts.log 处理建议修复")
        self.nfs_prerequisites(self.remote)
        return result

    def nfs_prerequisites(self, remote):
        require(all(shutil.which(t) for t in ("dpkg-deb", "unshare", "ss", "mountpoint")),
                "请在控制面补齐 NFS 测试所需的 dpkg-deb、unshare、ss 和 mountpoint")
        try:
            run("bash", "-ec", checks.PORT_CHECK)
            remote("bash", "-ec", checks.PORT_CHECK + """
config=$(/usr/sbin/sshd -T)
grep -Ex 'gatewayports (no|clientspecified)' <<< "$config"
grep -Ex 'allowtcpforwarding (yes|all|remote)' <<< "$config"
grep -Ex 'disableforwarding no' <<< "$config"
""")
            run("unshare", "--mount", "--net", "true")
            run("modprobe", "-n", "nfsd")
        except (OSError, sp.SubprocessError) as exc:
            raise RuntimeError("NFS 验收条件不满足，请检查两端 2049 端口、NFS 挂载、Worker SSH 回环反向转发及 Master nfsd 和命名空间") from exc

    def archive(self):
        if self.a.separate:
            return self.split_archive()
        if not self.downloaded and not self.a.source_on_worker:
            return super().download()
        if not self.downloaded:
            self.copy_from_worker(self.a.archive)
        path = self.root / rt.ARCHIVE
        require(Path(str(path) + ".sha256").read_text().split() == [self.a.sha256, rt.ARCHIVE]
                and digest(path) == self.a.sha256, "完整包 SHA256 不匹配，请更换可信完整包")
        return {"包来源": "隔离前备料" if self.downloaded else "Worker 本地文件经内网 SSH 回传"}

    def integrity(self):
        result = super().integrity()
        self.worker_root, self.worker_deps = profiles.select(self.kit, self.secondary)
        return result

    def dependencies(self):
        master_output = self.master_dependencies()
        sources = sorted(n for n in self.files if n.startswith("sealos-k8s-offline/"))
        if self.a.separate:
            sources.append(official.LOCK)
        size = sum((self.kit / n).stat().st_size for n in sources)
        size += sum((self.worker_root / n).stat().st_size for n in self.worker_deps)
        with (self.root / "hosts.log").open("a") as log:
            c.check_host(self.worker, "worker", remote_host=True, transport=self.initial,
                         stage_bytes=size + host.ENTRY.stat().st_size, log=log)
        c.transfer(self.initial, self.worker, self.stage_dir, self.kit, sources,
                   self.worker_root, self.worker_deps)
        self.preflight()
        action = "fresh-check" if self.a.check_only else "fresh-repair"
        argv = ["python3", "-I", "-B", "-u", self.entry, "_join", action,
                self.worker, self.master, self.second["machine"]]
        output = self.command("worker-dependencies", self.initial(self.worker, argv))
        require("Worker 空机离线依赖检查通过" in output, "Worker 未返回有效的依赖验证结果")
        if self.secondary.startswith("rocky\n"):
            require("RPM 签名已核对" in output, "缺少 Rocky 验签记录")
        result = {"系统依赖": "两端离线依赖模拟通过，Worker 暂存空间充足"}
        for role, log in (("Master", master_output), ("Worker", output)):
            for line in log.splitlines():
                if re.fullmatch(r"离线依赖待处理 (DEB|RPM) (无|[a-zA-Z0-9.,:_%+~ -]+)", line):
                    result[role + " 待处理依赖"] = line.split(" ", 1)[1]
        for line in output.splitlines():
            if line.startswith("Rocky 9 正式公钥 "):
                self.report.data["details"]["Rocky 公钥"] = line
            if line.startswith("RPM 签名已核对"):
                result["Worker RPM"] = line
        if "Rocky 9 官方公钥已修复" in output:
            result["自动修复"] = "已导入系统自带的 Rocky 9 正式公钥，并完成系统验签与 DNF 事务预演"
        return result

    def probe(self):
        require(self.guards == [self.master, self.worker], "两端公网限制未生效")
        for ip in self.guards:
            self.guard(ip, "probe")

    def install(self):
        self.preflight()
        self.probe()
        return self.install_master()

    def trust(self):
        self.check_cluster(False)
        require(self.worker_identity() == self.second, "Worker 身份变化，未追加 SSH 公钥")
        access.bootstrap(self.master, self.worker, self.a.bootstrap_key, self.a.host_fingerprint,
                         c.ssh, c.append_line)
        if self.bridge:
            # Switch the pinned transport before retiring the short-lived key.
            # This also keeps cleanup and guard removal reachable on failure.
            rejoin.verify(self.bridge, c.ssh, host.KEY)
            self.a.bootstrap_key = host.KEY
            require(rejoin.load(self.master, self.worker) == self.bridge, "临时授权记录已变化")
            rejoin.consume(self.master, self.worker, c.ssh)
            return {"SSH": "已切换至新部署密钥，回收旧部署授权及临时凭据，保留主机指纹校验"}
        return {"SSH": "已核实 Worker 指纹，仅授权来自首台 Master 的部署公钥"}

    def plan(self):
        self.check_cluster(False)
        self.command("plan", self.cli("add-worker", "--ips", self.worker, "--plan"))
        return {"加入预演": "通过，已检查 Worker 到新控制面及镜像仓库的连接"}

    def add(self):
        self.check_cluster(False)
        require(self.worker_identity() == self.second, "Worker 空机状态或身份变化，已停止加入")
        self.probe()
        text = self.command("add-worker", self.cli("add-worker", "--ips", self.worker))
        require("离线镜像已核验，允许 kubelet 启动" in text, "缺少 Worker 镜像放行记录")
        self.worker_uid = self.check_cluster(True)[self.worker]["uid"]
        return {"Worker UID": self.worker_uid, "扩容双向请求": rt.network_result(text, 12),
                "ctr/crictl 退避次数": text.count("正在写入，等待后重试")}

    def check(self):
        self.command("check", self.cli("check", "--worker-ip", self.worker))
        self.before = self.check_cluster(True)
        return {"部署复核": "集群与双机身份、节点角色、Ready 状态匹配"}

    def components(self):
        self.check_cluster(True)
        base = self.kit / "sealos-k8s-offline"
        result = checks.components(self.master, self.worker, base)
        expected = host.sealos_binary_sha(base=base)
        require(digest(Path(shutil.which("sealos"))) == expected, "已安装 Sealos 与离线归档的程序摘要不符")
        result["Sealos 程序 SHA256"] = expected
        result.update(checks.runtime_images(self.master, self.worker, base))
        return result

    def nfs(self):
        self.check_cluster(True)
        result = self.prepare()  # socat and mount.nfs are now installed on both hosts
        result.update(super().nfs())
        return result

    def health(self):
        self.check_cluster(True)
        result = checks.ingress_readiness()
        result.update(super().health())
        return result

    def cleanup(self):
        try:
            super().cleanup()
            if self.report.data["stages"].get("health", {}).get("result") == "PASS":
                self.check_cluster(True)
                checks.scope()
                run("bash", "-ec", checks.PORT_CHECK)
                checks.remote(self.worker, "bash", "-ec", checks.PORT_CHECK)
                require(not list(host.STATE.glob("*.pending.json")), "存在未完成的集群操作")
                require(not checks.remote(self.worker, "find", "/var/tmp", "-maxdepth", "1",
                                          "-name", "sealos-join.*", "-print"), "Worker 临时扩容目录未清理")
        finally:
            if self.stage_dir:
                require(re.fullmatch(REMOTE_DIR, str(self.stage_dir)), "拒绝删除未知目录")
                self.remote("python3", "-I", "-B", "-c",
                            "import shutil,sys; shutil.rmtree(sys.argv[1])", self.stage_dir, timeout=120)
                self.stage_dir = None
        return {"清理": "已清理本次 Worker 预检目录和临时验收工具，保留任务目录和日志"}

    def run(self):
        actions = [self.preflight, self.hosts, self.archive, self.integrity, self.dependencies, self.install,
                   self.trust, self.plan, self.add, self.check, self.verify, self.components, self.nfs, self.health]
        self.execute(actions[:len(self.report.order) - 1])


MASTER_STAGES = ["preflight", "hosts", "archive", "integrity", "dependencies", "install", "verify", "cleanup"]


class SingleMaster(Installer):
    """Only local split media. No Worker credentials, network download or reset."""

    def begin(self):
        self.report.data["mode"] = "master-check" if self.a.check_only else "master-install"
        self.preview = None

    def preflight(self):
        require(host.ENTRY and host.ENTRY.is_file(), "请使用已核验的单文件 k8s.py")
        require(shutil.disk_usage(self.root).free >= 5 * 1024**3, "任务目录请预留至少 5 GiB 空闲空间")
        current = host.fresh_identity(self.master)
        if hasattr(self, "first"):
            require(current == self.first, "首台 Master 身份已变化，停止安装")
        self.first = current
        primary = read(*OS)
        require(primary in {identity.strip() for _, identity in linux_packages.PROFILES.values()},
                "单机首装需要 Ubuntu 22.04 或 Rocky Linux 9.0 x86_64 空机")
        require(primary == getattr(self, "primary", primary), "首台 Master 系统指纹变化")
        self.primary = primary
        return {"空机核验": "首台 Master，无需 Worker", "系统": profiles.profile(self.primary)}

    def hosts(self):
        with (self.root / "hosts.log").open("x") as log:
            summary = c.check_host(self.master, "master", strict=True, log=log)
        try:
            self.guard(self.master, "check")
        except (OSError, sp.SubprocessError) as exc:
            raise RuntimeError("检查 egress.log、nft、systemd-run 和默认路由。预检未启用隔离") from exc
        details = {"Master 部署条件": summary}
        if self.a.storage:
            o = self.a.storage
            self.disk = nfs_server.preflight(o, preview=self.a.check_only, fresh=True)
            details["NFS 预检"] = f"{o.server}:{o.path}，默认存储类 {o.name}"
            if self.disk:
                details["数据盘预检"] = f"{self.disk.path}，{self.disk.size} 字节，序列号 {self.disk.serial}"
            rt.atomic(self.root / "storageclass.json",
                      json.dumps(nfs_server.storage_class(o), indent=2, ensure_ascii=False) + "\n")
        return details

    def archive(self):
        # Select the four files once. Do not fall back to a legacy kit or downloads.
        cli, image, companion, packages = official.scan(self.a.offline_dir, split_only=True)
        official.check_roles(cli, image, companion)
        official.check_packages(packages)
        self.a.archives = (cli, image, companion)
        self.a.packages_tar = packages
        self.a.packages_sha256 = official.checksum(packages, pinned_members=True)
        self.a.addons_sha256 = official.checksum(companion, pinned_members=True)
        if self.a.check_only:
            self.preview = tempfile.TemporaryDirectory(dir=self.root)
            self.kit = Path(self.preview.name) / "sealos-kit"
        result = self.split_archive()
        result.update({"组件包 SHA256": self.a.addons_sha256, "Linux 依赖归档 SHA256": self.a.packages_sha256})
        return result

    def integrity(self):
        result = super().integrity()
        for _, identity in linux_packages.PROFILES.values():
            if identity.strip() != self.primary:
                profiles.select(self.kit, identity)
        result["主依赖"] = profiles.profile(self.primary)
        return result

    def cli(self, action, *args):
        entry = self.kit / "k8s.py"
        require(entry.is_file() and not entry.is_symlink() and digest(entry) == self.files["k8s.py"],
                "工作目录的 k8s.py 已变化，拒绝执行")
        return [sys.executable, "-I", "-B", "-u", str(entry), action, "--master-ip", self.master, *args]

    def dependencies(self):
        output = self.master_dependencies()
        require("预检完成，未安装或修改主机" in output, "首台主机预检未完成，请查看 master-check.log")
        rocky = self.primary.startswith("rocky\n")
        preview = "NOKEY 350d275d，预检只使用临时 RPM 库" in output
        if rocky:
            require("RPM 签名已核对" in output or (preview and "独立验签通过" in output),
                    "缺少 Rocky 9 RPM 签名核验记录")
        method = "Rocky 9 DNF" if rocky else "Ubuntu APT"
        if preview:
            method = "Rocky 9 临时 RPM 库"
        result = {"系统依赖": method + " 离线事务模拟通过，已核对 K9s 及 Sealos CLI"}
        if not rocky and self.a.storage and self.a.storage.device:
            with (self.root / "ubuntu-nfs-check.log").open("x") as log, redirect_stdout(log):
                ubuntu_nfs.provision(self.kit, preview=True, fresh=True)
            result["Ubuntu 本机 NFS"] = "本地 DEB、存储工具及 NFS 服务 APT 事务模拟通过"
        if preview:
            result["Rocky 公钥"] = "系统缺少 350d275d。仅临时验签，正式安装时复核后再导入"
            print(result["Rocky 公钥"], flush=True)
        for line in output.splitlines():
            if re.fullmatch(r"离线依赖待处理 (DEB|RPM) (无|[a-zA-Z0-9.,:_%+~ -]+)", line):
                result["Master 待处理依赖"] = line.split(" ", 1)[1]
        return result

    def probe(self):
        require(self.guards == [self.master], "首台 Master 未启用临时出口隔离")
        self.guard(self.master, "probe")

    def install(self):
        require(not self.a.check_only, "预检任务不得安装")
        self.preflight()
        if self.a.storage:
            require(self.disk == nfs_server.preflight(self.a.storage, preview=False, fresh=True),
                    "NFS 数据盘与主机预检不一致")
        self.guards.append(self.master)
        self.guard(self.master, "on")
        self.report.data["details"]["隔离开始"] = rt.now() + " 首台 Master"
        self.probe()
        return self.install_master()

    def permanent_storage(self):
        self.check_cluster(False)
        self.probe()
        log = self.root / "nfs.log"
        print("常驻存储日志", log, flush=True)
        try:
            with log.open("x") as output, redirect_stdout(output):
                result = nfs_server.setup(self.a.storage, expected=self.disk, cluster_uid=self.uid,
                                          base=self.kit / official.BASE)
        except (OSError, RuntimeError, ValueError, sp.SubprocessError) as exc:
            raise RuntimeError(f"集群已创建，请检查 nfs.log 并使用 setup-nfs 单独重试，勿重装。{exc}") from exc
        self.check_cluster(False)
        self.probe()
        return result

    def verify(self):
        self.check_cluster(False)
        output = self.command("verify", self.cli("verify", "--k9s-ui"))
        pods = re.search(r"(?m)^K9s 只读终端已核对 pods ([1-9]\d*)$", output)
        require("K9s 只读终端已核对 nodes 1" in output.splitlines() and pods, "请检查 verify.log 中的 K9s 验收")
        base = self.kit / official.BASE
        require(official.selected(base) == self.selection, "集群镜像或 Sealos 版本记录发生变化")
        version = self.selection["ref"].rsplit(":", 1)[1]
        require(json.loads(c.kube("get", "--raw=/version"))["gitVersion"] == version,
                f"API Server 与目标 {version} 不符，请核对集群镜像")
        expected = host.sealos_binary_sha(base=base)
        binary = shutil.which("sealos")
        require(binary and digest(Path(binary)) == expected, "已安装的 Sealos 与选定归档不符")
        run("sealos", "inspect", self.selection["ref"], stdout=sp.DEVNULL)
        rejoin.pair(host.KEY)
        self.check_cluster(False)
        self.probe()
        return {"控制面": f"Kubernetes {version}，1 个 Ready Master，etcd、TLS、指标和四个配套组件通过",
                "K9s 只读视图": f"1 个节点，{pods[1]} 个 Pod", "Sealos 程序 SHA256": expected,
                "存储": "已检查 NFS CSI 驱动和节点注册，未测试外部共享读写",
                "维护入口": str(self.kit / "k8s.py"), "扩容": "在原 Master 使用 add-master 或 add-worker，无需重装"}

    def cleanup(self):
        if self.preview:
            self.preview.cleanup()
        return {"工作目录": "仅保留预检记录" if self.a.check_only else "保留当前任务的工作目录与日志"}

    def run(self):
        actions = [self.preflight, self.hosts, self.archive, self.integrity, self.dependencies]
        if not self.a.check_only:
            actions += [self.install, self.verify]
            if self.a.storage:
                actions.append(self.permanent_storage)
        self.execute(actions)
        if not self.a.check_only:
            print("请保留整个工作目录。验收和扩容使用", self.kit / "k8s.py", flush=True)


def local_args(master, directory, run_dir, check_only):
    if run_dir is not None:
        require(re.fullmatch(r"/[A-Za-z0-9._/-]+", str(run_dir)), "请指定不含空格的全新绝对任务路径")
    return argparse.Namespace(master_ip=master, worker_ip=None, offline_dir=Path(os.path.abspath(directory)),
                           run_dir=run_dir, check_only=check_only, isolate=not check_only,
                           version="单机分包", sha256="", separate=True, archive=None, archives=None,
                           packages_dir=None, packages_tar=None, packages_sha256=None,
                           sealos_sha256=None, k8s_sha256=None, addons_sha256=None)


def single_master(master, directory, run_dir=None, *, check_only=False, parent=None, storage=None):
    """Use the same code for standalone and nested single-Master installation."""
    a = local_args(master, directory, run_dir, check_only)
    a.storage = storage
    stages = MASTER_STAGES[:5] + ["cleanup"] if check_only else MASTER_STAGES
    if storage and not check_only:
        stages = MASTER_STAGES[:-1] + ["nfs", "cleanup"]
    job = (a, SingleMaster, stages, "空机预检" if check_only else "首次离线安装验收")
    return rt.subjob(parent, *job) if parent else rt.launch(*job)


class Rebuild(Fresh):
    """Explicit, UID-confirmed test-cluster replacement, followed by normal Fresh."""

    def __init__(self, a, report):
        super().__init__(a, report)
        report.data["mode"] = "split-roundtrip"

    def guard_ssh(self, ip, cmd, action):
        if not self.pin.exists():
            # Before reset use the original deployment key. On an early
            # failure Workflow also knows how to undo isolation via the bridge.
            return rt.Workflow.guard_ssh(self, ip, cmd, action)
        return super().guard_ssh(ip, cmd, action)

    def record(self, values):
        self.report.data["details"].update(values)
        self.report.save()

    def verify_live(self):
        require(host.ENTRY and host.ENTRY.is_file(), "请用已验证的单文件 k8s.py 运行")
        scanned = access.verified_host(self.worker, host.KEY, self.a.host_fingerprint)
        require(access.already_known(host.KEY.parent / "known_hosts", self.worker, scanned),
                "Worker 指纹必须与原部署信任记录一致")
        self.record(rt.Workflow.preflight(self))
        self.original = self.before
        self.record(rt.Workflow.hosts(self, filename="before-hosts.log"))
        self.primary, self.secondary = read(*OS), checks.remote(self.worker, *OS)
        require(self.primary == "ubuntu\n22.04\nx86_64" and
                self.secondary in (self.primary, "rocky\n9.0\nx86_64"), "不支持的原集群主机组合")
        self.nfs_prerequisites(lambda *cmd: checks.remote(self.worker, *cmd))
        require(shutil.disk_usage(self.root).free >= 10 * 1024**3, "分包重建任务目录至少需要 10 GiB")
        print("清理前双机预检通过，原 UID", self.a.expect_cluster_uid, self.a.expect_node_uid, flush=True)

    def prepare_media(self):
        if self.a.split_release:
            self.record(split_release.download(self.a, self.root, c.ssh))
        else:
            # Pin the original bytes outside all reset trees. Never revisit a
            # customer-controlled directory after the first destructive action.
            files = official.scan(self.a.offline_dir)
            require(files[2].name == official.COMPONENTS, "分包重建需要独立组件和 Linux 依赖包")
            dest = self.root / "media"
            dest.mkdir(mode=0o700)
            for src in (*files, self.a.offline_dir / linux_packages.ARCHIVE):
                sha = official.checksum(src)
                rt.copy_local(src, dest / src.name, 2**31)
                require(digest(dest / src.name) == sha, "本地分包传输不完整 " + src.name)
                (dest / (src.name + ".sha256")).write_text(sha + "  " + src.name + "\n")
            self.a.offline_dir = dest
            self.record({"分包来源": "本地私有副本，禁止联网回退"})
        self.kit = self.root / "reset-kit"
        self.record(self.archive())
        self.record(self.integrity())
        base = self.kit / official.BASE
        require(c.kubernetes_image(base) == c.K8S_IMAGE, "清理工具不支持该镜像，未移除节点")
        host.sealos_binary_sha(check_version=True, base=base)
        official.check_charts(base, self.selection["ref"].rsplit(":", 1)[1])
        self.command("inventory", self.cli("check", "--worker-ip", self.worker, "--before-reset"))
        rt.Workflow.hosts(self, recheck=True, filename="before-hosts.log")
        with split_release.staging(self.worker, c.ssh) as entry:
            c.transfer(c.ssh, self.worker, entry.parent, self.kit, [], self.worker_root, self.worker_deps)
            args = ["python3", "-I", "-B", "-u", entry, "_join", "live-deps", self.worker,
                    self.master, self.original[self.worker]["machine"]]
            output = self.command("before-worker", c.ssh(self.worker, args))
            require("Worker 在线节点离线依赖预演通过" in output, "Worker 离线依赖未通过")
        require(digest(self.kit / "k8s.py") == digest(host.ENTRY), "离线入口变化")
        print("清理前已验证四个分包、两端依赖、CLI、OCI、Chart 与重置范围", flush=True)

    def replace(self):
        remove = self.cli("remove-worker", "--ip", self.worker, "--prepare-rejoin")
        plan = self.command("remove-plan", [*remove, "--plan"])
        require(self.a.expect_node_uid in plan and "已核实重加目标" in plan, "移除预演未通过")
        for ip in (self.master, self.worker):
            self.guard(ip, "check")
        self.enable_guards()
        self.record({"隔离开始": rt.now() + " 清理前双机公网已阻断，内网与 SSH 管理应答保留"})
        require(checks.preflight(self.a) == self.original and digest(Path(c.CA)) == self.old_ca
                and checks.key_state(self.worker) == self.old_key, "移除前集群身份或 SSH 授权变化")
        print("移除预演及身份复核通过，开始移除 Worker", self.worker, flush=True)
        output = self.command("remove-worker", [*remove, "--expect-node-uid", self.a.expect_node_uid])
        checks.removed(self.a, self.original[self.master]["uid"])
        self.record({"移除 Worker": "旧 Worker 已清理，限时重加授权可用",
                     "历史日志": next((s for s in output.splitlines() if s.startswith("已清理 lvscare ")), "见移除日志")})
        reset = self.cli("reset")
        preview = self.command("reset-plan", [*reset, "--plan"])
        require(self.a.expect_cluster_uid in preview and "仅预演" in preview, "控制面重置预演未通过")
        checks.removed(self.a, self.original[self.master]["uid"])
        print("重置预演通过，开始重置 Master", self.master, flush=True)
        output = self.command("reset", [*reset, "--expect-cluster-uid", self.a.expect_cluster_uid])
        require("reset 完成，主机已通过空环境检查" in output, "未确认 Master 重置完成")
        self.record({"重置 Master": "原 UID、无卷和空机检查通过"})
        print("Worker 移除与 Master 重置完成，进入 fresh --offline-dir", self.a.offline_dir, flush=True)

    def begin(self):
        self.verify_live()
        self.prepare_media()
        self.replace()
        self.kit = self.root / "sealos-kit"
        super().begin()
        require(self.bridge and self.bridge["cluster"] == self.a.expect_cluster_uid
                and self.bridge["uid"] == self.a.expect_node_uid
                and c.match(self.first, self.original[self.master])
                and c.match(self.second, self.original[self.worker]), "重置后主机或凭据身份变化")

    def check(self):
        result = super().check()
        ca = digest(Path(c.CA))
        require(self.uid != self.a.expect_cluster_uid and ca != self.old_ca, "集群 UID 或 CA 未轮换")
        checks.rejoined(self.a, self.uid, self.old_key, self.original)
        return dict(result, **{"新 CA 文件 SHA256": ca,
                               "重建复核": "集群、CA 和节点 UID 均更新，原主机一致，其他 SSH 登录授权不变"})


def main():
    a = arguments()
    stages = STAGES
    if a.check_only:
        stages = STAGES[:5 if a.sha256 or a.separate else 2] + ["cleanup"]
    rt.launch(a, Fresh, stages, "双机预检" if a.check_only else "双节点首次离线安装验收")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit("未通过 " + (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__))
