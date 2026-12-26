#!/usr/bin/env python3
"""仅供双节点测试集群。核对身份和两端主机条件后，使用本地完整包或 GitHub Release 重建并验收。"""
import argparse
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import pwd
import stat
import re
import secrets
import shutil
import subprocess as sp
import sys
import tarfile
import tempfile
import time

import acceptance as checks
import cluster as c
import k9s_tool
import offline as host
import rejoin
import profiles
from offline import NFS_DEB, NFS_SHA, digest, require

SCRIPTS = Path(__file__).resolve().parent
ARCHIVE = "sealos-kit-amd64.tar"
STAGES = ["preflight", "hosts", "download", "integrity", "prepare", "plan", "isolate", "remove-worker",
          "reinstall", "add-worker", "verify", "components", "nfs", "health", "cleanup"]


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def atomic(path, text):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8",
                                     delete=False) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


class Report:
    def __init__(self, run, args, stages=STAGES, title="离线重装验收"):
        self.order, self.title = stages, title
        self.run = run.resolve()
        self.data = {"version": args.version, "sha256": args.sha256, "master": args.master_ip,
                     "worker": args.worker_ip, "start": now(), "result": "RUNNING", "stages": {},
                     "details": {"任务目录": str(self.run), "标准输入": "/dev/null"}}
        self.save()

    def save(self):
        d = self.data
        lines = [f"# {d['version']} {self.title}", "",
                 f"**{d['result']}**　{d['start']} 至 {d.get('end', '执行中')}", "",
                 f"Master {d['master']}" + (f"　Worker {d['worker']}" if d["worker"] else ""), "",
                 (f"预期 SHA256　`{d['sha256']}`" if d["sha256"] else "各文件摘要见验收记录"), "",
                 "| 阶段 | 结果 | 退出码 | 耗时（秒） | 开始时间 |",
                 "| --- | --- | ---: | ---: | --- |"]
        for name in self.order:
            stage = d["stages"].get(name, {})
            lines.append(f"| {name} | {stage.get('result', '未执行')} | {stage.get('code', '')} "
                         f"| {stage.get('seconds', '')} | {stage.get('start', '')} |")
            if stage.get("error"):
                lines.append(f"| {name} 错误 | {stage['error']} | | | |")
        lines += ["", "## 验收记录", ""]
        lines.extend(f"- **{k}**　{v}" for k, v in d["details"].items())
        lines.extend(["", "详细日志与状态文件按阶段保存在任务目录。请勿重复执行已完成的破坏性操作。", ""])
        atomic(self.run / "report.md", "\n".join(lines))
        atomic(self.run / "state.json", json.dumps(d, indent=2, ensure_ascii=False) + "\n")

    def stage(self, name, fn):
        stages = self.data["stages"]
        require(name in self.order and name not in stages, "未知阶段或重复执行同一阶段")
        if name != "cleanup":
            require(all(stages.get(dep, {}).get("result") == "PASS"
                        for dep in self.order[:self.order.index(name)]), f"{name} 前置步骤尚未成功")
        stage = stages[name] = {"start": now(), "result": "RUNNING"}
        self.save()
        start = time.monotonic()
        print(now(), "START", name, flush=True)
        try:
            values = fn()
            if values:
                self.data["details"].update(values)
            stage.update(result="PASS", code=0)
        except BaseException as exc:
            error = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            if getattr(exc, "api_operation", None):
                error = f"{error} kubectl {exc.api_operation}，尝试 {exc.api_attempts} 次"
            stage.update(result="FAIL", code=getattr(exc, "returncode", 1), error=error[:200])
            raise
        finally:
            stage.update(end=now(), seconds=round(time.monotonic() - start, 2))
            self.save()
            print(now(), name, stage["result"], stage["code"], flush=True)


def copy_local(source, target, limit):
    """Pin the opened regular file. Never modify the original or follow a link."""
    source = source.absolute()
    require(source.resolve() == source and source.is_file(), f"本地文件缺失或路径含链接 {source}")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(src.fileno())
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit, f"本地文件类型或大小异常 {source}")
        with target.open("xb") as out:
            remaining = info.st_size
            while remaining:
                data = src.read(min(remaining, 1024 * 1024))
                require(data, "本地文件被截断")
                out.write(data)
                remaining -= len(data)
            require(not src.read(1), "本地文件长度发生变化")


def unpack(folder, sha):
    source = folder / ARCHIVE
    sidecar = folder / (ARCHIVE + ".sha256")
    require(sidecar.read_text().split() == [sha, ARCHIVE] and digest(source) == sha,
            "离线包与锁定摘要、校验文件不一致")
    kit = folder / "sealos-kit"
    require(not os.path.lexists(kit), "不能复用已有解包目录")
    files = {}
    with tarfile.open(source, "r:") as tar:
        for entry in tar:
            p = Path(entry.name)
            require(p.parts and p.parts[0] == "sealos-kit" and ".." not in p.parts
                    and (entry.isfile() or entry.isdir()), "离线包包含不安全的路径或链接")
            dest = folder / p
            if entry.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(entry) as src, dest.open("xb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            files[str(dest.relative_to(kit))] = digest(dest)
    legacy = {"scripts/cluster.py", "scripts/rejoin.py", "scripts/storage_check.py",
              "scripts/offline.py", "scripts/k9s_tool.py"}
    require("k8s.py" in files or legacy <= files.keys(), "需要单文件版或兼容完整包")
    require("official.lock" not in files, "完整包禁止覆盖官方包选择，请使用原始完整包")
    host.verify_files(kit / "sealos-k8s-offline")
    host.verify_files(kit / "host-packages", host=True)
    for profile in (kit / "host-profiles").glob("*/host-packages"):
        host.verify_files(profile, host=True)
    k9s_tool.check_archive(kit / "tools" / k9s_tool.FILENAME)
    if "tools/" + NFS_DEB in files:
        require(files["tools/" + NFS_DEB] == NFS_SHA, "内置 NFS 验收工具摘要错误")
    return files


def network_result(text, count, ui=False):
    ok = len(re.findall(r"^HTTPS? 200 ", text, re.M))
    require(ok == count, f"实际成功请求 {ok}/{count}")
    if ui:
        require("K9s 只读终端已核对 nodes 2" in text, "K9s 节点视图未通过")
        match = re.search(r"K9s 只读终端已核对 pods (\d+)", text)
        require(match and int(match[1]) > 0, "K9s Pod 视图未通过")
        return {"K9s " + k9s_tool.VERSION: f"实际只读视图 2 节点，{match[1]} Pod",
                "独立网络验收": f"{ok}/{count}，Pod、DNS、Ingress 及 NodePort HTTP/HTTPS"}
    return f"{ok}/{count}"


class Workflow:
    def __init__(self, a, report):
        self.a, self.report = a, report
        self.root = report.run
        self.kit = self.root / "sealos-kit"
        self.tag = "kitproof" + secrets.token_hex(6)
        self.guards = []
        self.master, self.worker = a.master_ip, a.worker_ip
        self.pkg = self.root / "fixture.deb"
        self.fixture_origin = "完整包内置"
        self.parent = None

    def command(self, name, argv, cwd=None):
        print(now(), "开始执行", name, flush=True)
        with (self.root / (name + ".log")).open("xb") as log:
            sp.run(argv, cwd=cwd or (self.kit if self.kit.is_dir() else self.root), stdin=sp.DEVNULL, stdout=log,
                   stderr=sp.STDOUT, check=True, umask=0o022)
        text = (self.root / (name + ".log")).read_text(errors="replace")
        for line in text.splitlines():
            if line.startswith(("NFS CSI ", "NFS backend ", "NFS fixture stopped",
                                "K9s 只读终端已核对", "RPM 签名已核对", "已清理 lvscare ",
                                "已核对 Sealos CLI ", "reset 完成，主机已通过空环境检查")):
                print(line, flush=True)
        print(now(), "执行完成", name, flush=True)
        return text

    def cli(self, action, *args):
        script = self.kit / "k8s.py"
        if not script.is_file():
            script = self.kit / "scripts/cluster.py"
        return [sys.executable, "-B", "-u", str(script), action,
                "--master-ip", self.master, *args]

    def preflight(self):
        self.before = checks.preflight(self.a)
        self.old_ca = digest(Path(c.CA))
        self.old_key = checks.key_state(self.worker)
        require(shutil.disk_usage(self.root).free > 5 * 1024**3, "离线包工作区至少需要 5 GiB 空闲")
        return {"原集群 UID": self.a.expect_cluster_uid, "原 Worker UID": self.a.expect_node_uid,
                "原 Master UID": self.before[self.master]["uid"],
                "原 CA 文件 SHA256": self.old_ca, "初检": "两节点身份一致，无业务工作负载或卷"}

    def hosts(self, recheck=False, filename="hosts.log"):
        """Do not mistake active Kubernetes listeners for fresh-host conflicts."""
        with (self.root / filename).open("a" if recheck else "x") as log:
            master = c.check_host(self.master, "reinstall", live=True, log=log)
            size = 0
            if recheck:
                # The worker receives the base artifacts and its own OS profile.
                size = sum(p.stat().st_size for p in (self.kit / "sealos-k8s-offline").rglob("*")
                           if p.is_file())
                size += sum((self.worker_root / name).stat().st_size for name in self.worker_deps)
                size += (self.kit / ("k8s.py" if "k8s.py" in self.files else "scripts/offline.py")).stat().st_size
            worker = c.check_host(self.worker, "worker", live=True, remote_host=True,
                                  stage_bytes=size, log=log)
            return {"Master 部署条件": master, "Worker 部署条件": worker}

    def download(self):
        if self.a.archive:
            src = self.a.archive
            target = self.root / ARCHIVE
            side = Path(str(src) + ".sha256")
            checksum = self.root / (ARCHIVE + ".sha256")
            with (self.root / "download.log").open("x") as log:
                print("来源 本地完整离线包", src, file=log, flush=True)
                copy_local(side, checksum, 1024)
                require(checksum.read_text("ascii").split() == [self.a.sha256, src.name],
                        "本地校验文件与可信 SHA256 或文件名不符")
                copy_local(src, target, 2**31)
                require(digest(target) == self.a.sha256, "本地完整包 SHA256 不符")
                if src.name != ARCHIVE:
                    checksum.write_text(f"{self.a.sha256}  {ARCHIVE}\n")
                size = target.stat().st_size
                print(ARCHIVE, size, "SHA256 OK", self.a.sha256, file=log)
            return {"包来源": f"本地完整离线包 {src}，{size} 字节，校验文件及可信摘要一致",
                    "联网下载": "未调用 GitHub 或在线软件源"}
        fetch = [host.ENTRY, "download"] if host.ENTRY else [SCRIPTS / "fetch-kit.py"]
        output = self.command("download", [sys.executable, "-B", "-u", *fetch,
                                           "--version", self.a.version, "--sha256", self.a.sha256,
                                           "--jobs", str(self.a.jobs)])
        return {"下载": next(line for line in reversed(output.splitlines()) if line.startswith("来源 ")),
                "入口自动切换次数": output.count("自动切换到")}

    def integrity(self):
        self.files = unpack(self.root, self.a.sha256)
        if self.a.archive:
            require("k8s.py" in self.files, "本地重装需要包含 k8s.py 的完整包")
            if host.ENTRY:
                require(self.files["k8s.py"] == digest(host.ENTRY), "外部入口与完整包中的 k8s.py 不一致")
            self.report.data["details"]["单文件 SHA256"] = self.files["k8s.py"]
        atomic(self.root / "manifest.json", json.dumps(self.files, indent=2))
        return {"归档校验": f"SHA256 匹配，{(self.root / ARCHIVE).stat().st_size} 字节，"
                           f"{len(self.files)} 个文件，系统依赖、原始镜像清单及 K9s 已核验"}

    def guard_ssh(self, ip, cmd, action):
        result = c.ssh(ip, cmd)
        if (rejoin.location(ip) / "identity").is_file() and action == "off":
            result[result.index("-i") + 1] = str(rejoin.location(ip) / "identity")
        return result

    @property
    def local_media(self):
        return self.a.archive or getattr(self.a, "separate", False)

    def guard(self, ip, action):
        # Child jobs run in the same process under the parent's lock. A second
        # nft table would reject packets before our counter could observe them.
        if self.parent is not None:
            require(ip in self.parent.guards and action in ("check", "on", "probe"),
                    "上层隔离规则与本阶段主机不匹配")
            return self.parent.guard(ip, "probe")
        script = host.resource("egress-check.sh")
        if self.local_media and action != "off":
            action += "-local"
        cmd = ["bash", "-s", "--", action, self.tag]
        if ip != self.master:
            cmd = self.guard_ssh(ip, cmd, action)
        with (self.root / "egress.log").open("a") as out:
            print(now(), action, ip, self.tag, file=out, flush=True)
            try:
                sp.run(cmd, input=script, text=True, stdout=out, stderr=sp.STDOUT, timeout=35, check=True)
            except sp.CalledProcessError:
                if action != "off" or ip == self.master or not host.KEY.is_file():
                    raise
                sp.run(c.ssh(ip, ["bash", "-s", "--", action, self.tag]), input=script,
                       text=True, stdout=out, stderr=sp.STDOUT, timeout=35, check=True)

    def fetch_fixture(self):
        require(not self.local_media, "本地模式禁止联网获取工具")
        # Keep the run directory private. Drop privileges before invoking APT.
        apt = pwd.getpwnam("_apt")
        with tempfile.TemporaryDirectory(prefix="sealos-nfs-deb-", dir="/var/tmp") as tmp:
            os.chown(tmp, apt.pw_uid, apt.pw_gid)
            with (self.root / "nfs-download.log").open("xb") as log:
                sp.run(["apt-get", "-o", "Acquire::Retries=3", "-o", "Acquire::http::Timeout=20",
                        "download", "nfs-kernel-server=1:2.6.1-1ubuntu1.2"], cwd=tmp,
                       stdin=sp.DEVNULL, stdout=log, stderr=sp.STDOUT, check=True,
                       user=apt.pw_uid, group=apt.pw_gid, extra_groups=[], umask=0o077)
            packages = list(Path(tmp).glob("nfs-kernel-server*amd64.deb"))
            require(len(packages) == 1, "找不到指定的 NFS 验收软件包")
            fd = os.open(packages[0], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as src, self.pkg.open("xb") as dst:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == apt.pw_uid
                        and info.st_nlink == 1, "NFS 验收工具来源不可信")
                dst.write(src.read(2 * 1024 * 1024))

    def stage_fixture(self):
        source = self.a.nfs_deb or self.kit / "tools" / NFS_DEB
        if not self.local_media and not self.a.nfs_deb and not (self.kit / "k8s.py").exists() and not source.exists():
            # Only the legacy, online Release workflow may fetch a missing v1.4.0 fixture.
            self.fetch_fixture()
            origin = "旧版联网备料"
        else:
            require(source.is_file(), "缺少 NFS 验收工具，需重新构建完整包或提供 --nfs-deb")
            copy_local(source, self.pkg, 2 * 1024 * 1024)
            origin = "本地指定" if self.a.nfs_deb else self.fixture_origin
        require(digest(self.pkg) == NFS_SHA, "NFS 验收工具摘要错误")
        print("NFS 验收工具", origin, NFS_SHA, flush=True)
        return {"NFS 验收工具": f"{origin} {NFS_DEB}，SHA256 {NFS_SHA}，仅临时解包",
                "存储环境": "隔离网络、回环 NFSv4.1、SSH 反向转发"}

    def prepare(self):
        identify = ["sh", "-ec", '. /etc/os-release; printf "%s\\n" "$ID" "$VERSION_ID" "$(uname -m)"']
        master = host.read(*identify)
        worker = checks.remote(self.worker, *identify)
        require(profiles.select(self.kit, master)[0] == self.kit, "主机系统与默认依赖不匹配")
        self.worker_root, self.worker_deps = profiles.select(self.kit, worker)
        self.report.data["details"]["系统依赖"] = f"{profiles.profile(master)} / {profiles.profile(worker)}"
        if self.a.isolate and not self.guards:
            for ip in (self.master, self.worker):
                self.guard(ip, "check")
        if self.a.nfs_server:
            return {"存储环境": "使用指定 NFSv4.1 测试共享"}
        require(all(shutil.which(n) for n in ("dpkg-deb", "unshare", "socat", "ss", "mountpoint")),
                "隔离 NFS 测试所需工具不全")
        host.run("bash", "-ec", checks.PORT_CHECK)
        host.run("unshare", "--mount", "--net", "true")
        checks.remote(self.worker, "bash", "-ec", checks.PORT_CHECK +
                      "\n/usr/sbin/sshd -T | grep -Ex 'gatewayports (no|clientspecified)'")
        return self.stage_fixture()

    def plan(self):
        require(checks.preflight(self.a) == self.before, "备料期间集群发生变化")
        self.hosts(recheck=True)
        self.removal = self.cli("remove-worker", "--ip", self.worker, "--prepare-rejoin")
        result = self.command("plan", [*self.removal, "--plan"])
        require(self.a.expect_node_uid in result and "已核实重加目标" in result, "移除预演未通过")
        return {"清理前复检": "两端主机条件与 Worker 暂存空间已再次核对"}

    def enable_guards(self):
        for ip in (self.master, self.worker):
            self.guards.append(ip)
            self.guard(ip, "on")
            self.guard(ip, "probe")

    def start_offline(self):
        # Validate the exact targets before changing even a temporary network rule.
        checks.preflight(self.a)
        for ip in (self.master, self.worker):
            self.guard(ip, "check")
        self.enable_guards()
        self.report.data["details"]["隔离开始"] = now()
        print(now(), "双机公网隔离已验证，即将开始第 1 阶段", flush=True)

    def isolate(self):
        if not self.a.isolate:
            return {"出口": "未限制公网出口"}
        if self.a.archive:
            require(self.guards == [self.master, self.worker], "双机隔离未建立")
            for ip in self.guards:
                self.guard(ip, "probe")
            return {"出口": "本地模式，第 1 阶段前已限制两端公网出口，移除前复测通过"}
        self.enable_guards()
        return {"出口": "两端公网 HTTPS 探测被拒绝，保留内网与管理连接"}

    def remove(self):
        require(checks.preflight(self.a) == self.before, "移除前集群身份变化")
        output = self.command("remove-worker", [*self.removal, "--expect-node-uid", self.a.expect_node_uid])
        checks.removed(self.a, self.before[self.master]["uid"])
        summary = next((s for s in output.splitlines() if s.startswith("已清理 lvscare ")), None)
        if self.a.archive:
            require(summary, "未记录 lvscare 日志清理结果")
        if summary:
            self.report.data["details"]["Worker 历史日志"] = summary
        return {"移除后": "仅剩原 Master，Worker 运行时已停止，限时凭据实测可用"}

    def reinstall(self):
        checks.removed(self.a, self.before[self.master]["uid"])
        text = self.command("reinstall", self.cli("reinstall", "--expect-cluster-uid",
                                                   self.a.expect_cluster_uid))
        self.uid, nodes = c.guard(self.master)
        ca = digest(Path(c.CA))
        require(list(nodes) == [self.master] and self.uid != self.a.expect_cluster_uid
                and ca != self.old_ca and "reset 完成，主机已通过空环境检查" in text,
                "重装未通过空环境、身份或 CA 轮换核验")
        return {"新集群 UID": self.uid, "新 CA 文件 SHA256": ca, "空环境检查": "通过",
                "单节点请求": network_result(text, 6)}

    def add(self):
        text = self.command("add-worker", self.cli("add-worker", "--ips", self.worker))
        require("离线镜像已核验，允许 kubelet 启动" in text, "缺少 Worker 镜像放行记录")
        nodes = checks.rejoined(self.a, self.uid, self.old_key, self.before)
        return {"新 Master UID": nodes[self.master]["uid"], "新 Worker UID": nodes[self.worker]["uid"],
                "SSH": "新密钥登录通过，旧授权及临时凭据已回收，其他授权不变",
                "扩容双向请求": network_result(text, 12),
                "ctr/crictl 退避次数": text.count("正在写入，等待后重试"),
                "镜像启动顺序": "校验完成后放行"}

    def verify(self):
        text = self.command("verify", self.cli("verify", "--smoke", "--k9s-ui"))
        return network_result(text, 18, ui=True)

    def nfs(self):
        require(c.guard(self.master, self.kit / "sealos-k8s-offline")[0] == self.uid, "NFS 验收前集群身份变化")
        cmd = self.cli("verify")
        if self.a.nfs_server:
            text = self.command("nfs", [*cmd, "--nfs-server", self.a.nfs_server,
                                       "--nfs-share", self.a.nfs_share])
        else:
            with tempfile.TemporaryDirectory(prefix="kit-nfs-", dir="/var/tmp") as tmp:
                script = Path(tmp) / "nfs-fixture.sh"
                script.write_text(host.resource("nfs-fixture.sh"))
                text = self.command("nfs", ["bash", script, self.worker,
                                            self.pkg, *cmd], tmp)
        require(all(t in text for t in ("NFS CSI writer ", "NFS CSI reader-0 ",
                                        "NFS CSI 动态供给、重新挂载和回收通过")), "存储读写证据不完整")
        checks.scope()
        return {"NFS CSI": "32 MiB RWX，动态供给、Master 写入、Worker 重挂读取、回收通过"}

    def health(self):
        if self.a.isolate:
            for ip in self.guards:
                self.guard(ip, "probe")
        require(self.files == {str(p.relative_to(self.kit)): digest(p)
                               for p in self.kit.rglob("*") if p.is_file()}, "运行目录内容变化")
        result = checks.health(self.master, self.uid, self.kit / "sealos-k8s-offline")
        if self.local_media:
            name = "kube-sealos-lvscare-" + self.before[self.worker]["name"]
            pod = c.get("-n", "kube-system", "pod", name)
            statuses = pod["status"]["containerStatuses"]
            require(len(statuses) == 1 and statuses[0]["ready"] and statuses[0]["restartCount"] == 0,
                    "新 Worker 的 lvscare 未就绪或重启计数非零")
            result["lvscare"] = "Ready，重启计数 0"
        return result

    def cleanup(self):
        self.pkg.unlink(missing_ok=True)
        return {"清理": "临时测试工具已清理"}

    def restore_guards(self):
        if self.parent is not None:
            if self.guards:
                self.report.data["details"]["出口隔离"] = "已复测，外层任务在整体验收结束时统一撤销"
            return
        failed = []
        for ip in reversed(self.guards):
            try:
                self.guard(ip, "off")
            except Exception:
                failed.append(ip)
        require(not failed, "临时出口限制未确认撤销 " + ",".join(failed))
        if self.guards:
            self.report.data["details"]["出口恢复"] = now() + " 已撤销本轮网络规则及定时器"

    def finish_offline(self):
        if not self.local_media or not self.a.isolate:
            return
        if self.report.data["stages"].get("health"):
            for ip in self.guards:
                self.guard(ip, "probe")
            self.report.data["details"]["隔离终检"] = now() + " 第 15 阶段后双机仍阻断公网"
            print(now(), "第 15 阶段后双机公网隔离复测通过", flush=True)

    def begin(self):
        if self.a.archive and self.a.isolate:
            self.start_offline()

    def run(self):
        self.execute([self.preflight, self.hosts, self.download, self.integrity, self.prepare,
                      self.plan, self.isolate, self.remove, self.reinstall, self.add, self.verify,
                      lambda: checks.components(self.master, self.worker, self.kit / "sealos-k8s-offline"),
                      self.nfs, self.health])

    def execute(self, actions):
        stage = self.report.stage
        try:
            try:
                order = self.report.order
                require(order[-1] == "cleanup" and len(actions) == len(order) - 1, "阶段与执行程序不匹配")
                try:
                    self.begin()
                except BaseException as exc:
                    # Keep the complete offline window outside the numbered steps,
                    # but still leave a specific preflight failure in the report.
                    def failed(error=exc):
                        raise error
                    stage(order[0], failed)
                for name, fn in zip(order, actions):
                    stage(name, fn)
            finally:
                try:
                    stage("cleanup", self.cleanup)
                    self.finish_offline()
                finally:
                    self.restore_guards()
        except BaseException as exc:
            self.report.data["details"]["任务失败"] = str(exc)[:200] if isinstance(exc, RuntimeError) else type(exc).__name__
            self.report.data["result"] = "FAIL"
            raise
        else:
            self.report.data["result"] = "PASS"
        finally:
            self.report.data["details"]["主进程只读 API 重试次数"] = c.API_RETRIES
            self.report.data["end"] = now()
            self.report.save()
            print("验收报告", self.root / "report.md", flush=True)
            if self.parent is None and self.report.data.get("mode") in {
                    "expansion", "split-reset", "split-reset-plan", "single-then-expand", "single-expand-plan",
                    "nfs-verify"}:
                import lifecycle
                try:
                    lifecycle.bundle(self.root)
                except Exception as exc:
                    # Never mask a failure of a mutation, or encourage a second add/reset.
                    print("验收包未生成，请直接查看任务目录，勿重放变更", type(exc).__name__, file=sys.stderr)
                    if self.report.data["result"] == "PASS":
                        self.report.data["details"]["证据归档"] = "失败，集群操作已完成，请核实报告后单独回传"
                        self.report.save()
                        raise RuntimeError("集群操作已完成，但证据归档失败，勿重复清理或扩容") from exc


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--master-ip", required=True, type=host.ipv4)
    parser.add_argument("--worker-ip", required=True, type=host.ipv4)
    parser.add_argument("--expect-cluster-uid", required=True, help="即将销毁的 kube-system UID")
    parser.add_argument("--expect-node-uid", required=True, help="即将移除的 Worker UID")
    origin = parser.add_mutually_exclusive_group(required=True)
    origin.add_argument("--version", help="联网获取指定 GitHub Release，格式 vX.Y.Z")
    origin.add_argument("--archive", type=Path, help="本地完整离线包，旁边须有同名 .sha256，禁止联网回退")
    origin.add_argument("--split-release", help="分包 GitHub Release 版本，自动备料，清理后执行 fresh")
    origin.add_argument("--offline-dir", type=Path, help="本地四个分包与同名校验文件，禁止联网")
    parser.add_argument("--source-on-worker", action="store_true", help="分包指定由 Worker 联网，默认自动判断")
    parser.add_argument("--release-checksums", type=Path, help="未内置分包版本的可信 SHA256SUMS")
    parser.add_argument("--host-fingerprint", help="分包重建必填，独立核实的 Worker Ed25519 SHA256 指纹")
    parser.add_argument("--sha256", help="旧版完整包必填，从可信来源获取的完整包 SHA256")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--run-dir", type=Path, help="新建的任务目录，默认位于 /opt/sealos-release")
    parser.add_argument("--isolate", action="store_true", help="限制两端公网出口。本地包覆盖全部 15 阶段，联网包在下载后限制")
    parser.add_argument("--single-then-expand", action="store_true",
                        help="专用测试集群，四分包清理后先 install 单机再扩容 Worker，独立核对扩容 UID")
    parser.add_argument("--plan", action="store_true",
                        help="配合 --single-then-expand 只做双机、四分包和移除预检，不重置")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test-nfs", action="store_true", help="启用一次性本机隔离 NFS 服务")
    mode.add_argument("--nfs-server", type=host.ipv4, help="现有专用测试 NFSv4.1 地址")
    parser.add_argument("--nfs-share")
    parser.add_argument("--nfs-deb", type=Path, help="预置的临时 NFS 工具 deb，仅限 --test-nfs")
    a = parser.parse_args(argv)
    for uid in (a.expect_cluster_uid, a.expect_node_uid):
        require(re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", uid), "UID 格式错误")
    require(a.master_ip != a.worker_ip and a.expect_cluster_uid != a.expect_node_uid, "目标不能重复")
    require(not a.plan or a.single_then_expand, "--plan 仅配合 --single-then-expand，未执行任何操作")
    require(not a.single_then_expand or a.offline_dir,
            "--single-then-expand 需要本地 --offline-dir，不允许切换到联网备料")
    if a.split_release is not None or a.offline_dir:
        require(not (a.sha256 or a.nfs_server or a.nfs_share or a.nfs_deb),
                "分包重建固定隔离并使用内置 NFS 验收工具，不接受完整包摘要或外部 NFS 参数")
        require(a.host_fingerprint, "分包重建须指定 --host-fingerprint 核实 Worker 身份")
        from fresh import arguments as fresh_arguments
        args = ["--master-ip", a.master_ip, "--worker-ip", a.worker_ip, "--jobs", str(a.jobs),
                "--host-fingerprint", a.host_fingerprint]
        args += (["--offline-dir", str(a.offline_dir)] if a.offline_dir else ["--split-release", a.split_release])
        if a.run_dir:
            args += ["--run-dir", str(a.run_dir)]
        if a.release_checksums:
            args += ["--release-checksums", str(a.release_checksums)]
        if a.source_on_worker:
            args.append("--source-on-worker")
        split = fresh_arguments(args)
        split.expect_cluster_uid, split.expect_node_uid = a.expect_cluster_uid, a.expect_node_uid
        split.single_then_expand, split.plan = a.single_then_expand, a.plan
        return split
    require(not (a.host_fingerprint or a.source_on_worker or a.release_checksums),
            "旧完整包不支持分包参数，请改用 --split-release 或 --offline-dir")
    require(a.sha256 and (a.test_nfs or a.nfs_server), "旧完整包必须提供 --sha256 和 NFS 验收方式")
    if a.archive:
        import official
        official.require_full_name(a.archive)
        a.archive = Path(os.path.abspath(a.archive))
        require(re.fullmatch(r"[A-Za-z0-9._-]+\.tar", a.archive.name), "本地完整包文件名无效")
        a.version = "local-" + a.sha256[:12]
    elif not re.fullmatch(r"v\d+\.\d+\.\d+", a.version):
        raise RuntimeError("版本不合法")
    require(re.fullmatch("[a-f0-9]{64}", a.sha256)
            and 1 <= a.jobs <= 64, "版本、SHA256 或并发数不合法")
    if a.nfs_server:
        require(not a.nfs_deb and re.fullmatch(r"/[A-Za-z0-9._/-]*", a.nfs_share or "")
                and ".." not in Path(a.nfs_share).parts, "需要有效的 --nfs-share 共享路径")
    else:
        require(a.nfs_share is None, "--test-nfs 不接受 --nfs-share")
    return a


def subjob(parent, a, workflow, stages, title):
    """Only a live, locked workflow can delegate a fresh direct subdirectory."""
    path = a.run_dir
    require(path.parent == parent.root and path.resolve() == path and
            not os.path.lexists(path) and re.fullmatch("[a-z-]+", path.name),
            "子任务必须使用全新的独立目录")
    path.mkdir(mode=0o700)
    report = Report(path, a, stages, title)
    job = workflow(a, report)
    job.parent = parent
    job.run()
    require(report.data["result"] == "PASS" and list(report.data["stages"]) == stages
            and all(s.get("code") == 0 and s["result"] == "PASS" for s in report.data["stages"].values()),
            "子任务未完整通过 " + path.name)
    return report.data


def launch(a, workflow=Workflow, stages=STAGES, title="离线重装验收"):
    host.linux()
    os.environ.update(PYTHONDONTWRITEBYTECODE="1", DEBIAN_FRONTEND="noninteractive")
    os.umask(0o077)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    with open("/run/sealos-roundtrip.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = a.run_dir or Path("/opt/sealos-release") / ("run-" + secrets.token_hex(8))
        if getattr(a, "offline_dir", None) and (not a.worker_ip or getattr(a, "single_then_expand", False)):
            require(a.offline_dir not in path.parents and a.offline_dir != path,
                    "单机任务目录不能写入输入介质，请用 --run-dir 指定离线目录以外的新目录")
        require(path.is_absolute() and path.resolve() == path and not os.path.lexists(path),
                "任务目录必须是全新的绝对路径，不能包含链接")
        for parent in path.parents:
            if parent.exists():
                require(parent.stat().st_uid == 0 and not parent.stat().st_mode & 0o022,
                        "请使用仅 root 可写的父目录")
        for tree in (*c.reset.TREES, host.STATE, host.KEY.parent):
            require(tree not in path.parents and tree != path and tree not in SCRIPTS.parents,
                    "任务目录和入口脚本须在集群清理范围外")
        path.mkdir(mode=0o700, parents=True)
        print("任务目录", path, flush=True)
        report = Report(path, a, stages, title)
        workflow(a, report).run()
        return report.data


def main():
    a = arguments()
    if getattr(a, "single_then_expand", False):
        import lifecycle
        return lifecycle.rehearse(a)
    if getattr(a, "separate", False):
        from fresh import Rebuild, STAGES as fresh_stages
        launch(a, Rebuild, fresh_stages, "双节点分包重建及离线首装验收")
    else:
        launch(a)


def cli_main():
    try:
        main()
    except Exception as exc:
        print("未通过", str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    cli_main()
