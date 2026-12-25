#!/usr/bin/env python3
"""Run a verified Release on a disposable Master + Worker cluster. Erases the old cluster."""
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
from offline import digest, require

SCRIPTS = Path(__file__).resolve().parent
ARCHIVE = "sealos-kit-amd64.tar"
NFS_SHA = "45d38cb8e10bfa42aba149067a6ed31b1741e679a5903f3b3c164b1a93dfc35c"
STAGES = ["preflight", "download", "integrity", "prepare", "plan", "isolate", "remove-worker",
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
    def __init__(self, run, args):
        self.run = run.resolve()
        self.data = {"version": args.version, "sha256": args.sha256, "master": args.master_ip,
                     "worker": args.worker_ip, "start": now(), "result": "RUNNING", "stages": {},
                     "details": {"任务目录": str(self.run), "标准输入": "/dev/null"}}
        self.save()

    def save(self):
        d = self.data
        lines = [f"# {d['version']} 离线重装验收", "",
                 f"**{d['result']}**　{d['start']} 至 {d.get('end', '执行中')}", "",
                 f"Master {d['master']}　Worker {d['worker']}", "",
                 f"预期 SHA256　`{d['sha256']}`", "",
                 "| 阶段 | 结果 | 退出码 | 耗时（秒） | 开始时间 |",
                 "| --- | --- | ---: | ---: | --- |"]
        for name in STAGES:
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
        require(name not in stages, "拒绝重复执行同一阶段")
        if name != "cleanup":
            require(all(stages.get(dep, {}).get("result") == "PASS"
                        for dep in STAGES[:STAGES.index(name)]), f"{name} 前置步骤尚未成功")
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
            stage.update(result="FAIL", code=getattr(exc, "returncode", 1), error=error[:200])
            raise
        finally:
            stage.update(end=now(), seconds=round(time.monotonic() - start, 2))
            self.save()
            print(now(), name, stage["result"], stage["code"], flush=True)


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
    require({"scripts/cluster.py", "scripts/rejoin.py", "scripts/storage_check.py",
             "scripts/offline.py", "scripts/k9s_tool.py"} <= files.keys(), "需要 v1.3.1 或兼容完整包")
    host.verify_files(kit / "sealos-k8s-offline")
    host.verify_files(kit / "host-packages", host=True)
    for profile in (kit / "host-profiles").glob("*/host-packages"):
        host.verify_files(profile, host=True)
    k9s_tool.check_archive(kit / "tools" / k9s_tool.FILENAME)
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

    def command(self, name, argv, cwd=None):
        with (self.root / (name + ".log")).open("xb") as log:
            sp.run(argv, cwd=cwd or (self.kit if self.kit.is_dir() else self.root), stdin=sp.DEVNULL, stdout=log,
                   stderr=sp.STDOUT, check=True, umask=0o022)
        return (self.root / (name + ".log")).read_text(errors="replace")

    def cli(self, action, *args):
        return [sys.executable, "-B", "-u", str(self.kit / "scripts/cluster.py"), action,
                "--master-ip", self.master, *args]

    def preflight(self):
        self.before = checks.preflight(self.a)
        self.old_ca = digest(Path(c.CA))
        self.old_key = checks.key_state(self.worker)
        require(shutil.disk_usage(self.root).free > 5 * 1024**3, "离线包工作区至少需要 5 GiB 空闲")
        return {"原集群 UID": self.a.expect_cluster_uid, "原 Worker UID": self.a.expect_node_uid,
                "原 Master UID": self.before[self.master]["uid"],
                "原 CA 文件 SHA256": self.old_ca, "初检": "两节点身份一致，无业务工作负载或卷"}

    def download(self):
        output = self.command("download", [sys.executable, "-B", "-u", SCRIPTS / "fetch-kit.py",
                                           "--version", self.a.version, "--sha256", self.a.sha256,
                                           "--jobs", str(self.a.jobs)])
        return {"下载": next(line for line in reversed(output.splitlines()) if line.startswith("来源 ")),
                "入口自动切换次数": output.count("自动切换到")}

    def integrity(self):
        self.files = unpack(self.root, self.a.sha256)
        atomic(self.root / "manifest.json", json.dumps(self.files, indent=2))
        return {"归档校验": f"SHA256 匹配，{(self.root / ARCHIVE).stat().st_size} 字节，"
                           f"{len(self.files)} 个文件，系统依赖、原始镜像清单及 K9s 已核验"}

    def guard(self, ip, action):
        script = (SCRIPTS / "egress-check.sh").read_text()
        cmd = ["bash", "-s", "--", action, self.tag]
        if ip != self.master:
            cmd = c.ssh(ip, cmd)
            if (rejoin.location(ip) / "identity").is_file() and action == "off":
                cmd[cmd.index("-i") + 1] = str(rejoin.location(ip) / "identity")
        with (self.root / "egress.log").open("a") as out:
            try:
                sp.run(cmd, input=script, text=True, stdout=out, stderr=sp.STDOUT, timeout=35, check=True)
            except sp.CalledProcessError:
                if action != "off" or ip == self.master or not host.KEY.is_file():
                    raise
                sp.run(c.ssh(ip, ["bash", "-s", "--", action, self.tag]), input=script,
                       text=True, stdout=out, stderr=sp.STDOUT, timeout=35, check=True)

    def fetch_fixture(self):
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

    def prepare(self):
        identify = ["sh", "-ec", '. /etc/os-release; printf "%s\\n" "$ID" "$VERSION_ID" "$(uname -m)"']
        master = host.read(*identify)
        worker = checks.remote(self.worker, *identify)
        require(profiles.select(self.kit, master)[0] == self.kit, "主机系统与默认依赖不匹配")
        profiles.select(self.kit, worker)
        self.report.data["details"]["系统依赖"] = f"{profiles.profile(master)} / {profiles.profile(worker)}"
        if self.a.isolate:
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
        if self.a.nfs_deb:
            shutil.copyfile(self.a.nfs_deb, self.pkg)
        else:
            self.fetch_fixture()
        require(digest(self.pkg) == NFS_SHA, "NFS 验收工具摘要错误")
        return {"存储环境": "隔离网络、回环 NFSv4.1、SSH 反向转发，测试工具已校验"}

    def plan(self):
        require(checks.preflight(self.a) == self.before, "下载期间集群发生变化")
        self.removal = self.cli("remove-worker", "--ip", self.worker, "--prepare-rejoin")
        result = self.command("plan", [*self.removal, "--plan"])
        require(self.a.expect_node_uid in result and "已核实重加目标" in result, "移除预演未通过")

    def isolate(self):
        if not self.a.isolate:
            return {"出口": "未限制公网出口"}
        for ip in (self.master, self.worker):
            self.guards.append(ip)
            self.guard(ip, "on")
            self.guard(ip, "probe")
        return {"出口": "两端公网 HTTPS 探测被拒绝，保留内网与管理连接"}

    def remove(self):
        require(checks.preflight(self.a) == self.before, "移除前集群身份变化")
        self.command("remove-worker", [*self.removal, "--expect-node-uid", self.a.expect_node_uid])
        checks.removed(self.a, self.before[self.master]["uid"])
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
        require(c.guard(self.master)[0] == self.uid, "NFS 验收前集群身份变化")
        cmd = self.cli("verify")
        if self.a.nfs_server:
            text = self.command("nfs", [*cmd, "--nfs-server", self.a.nfs_server,
                                       "--nfs-share", self.a.nfs_share])
        else:
            with tempfile.TemporaryDirectory(prefix="kit-nfs-", dir="/var/tmp") as tmp:
                text = self.command("nfs", ["bash", SCRIPTS / "nfs-fixture.sh", self.worker,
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
        return checks.health(self.master, self.uid)

    def cleanup(self):
        failed = []
        for ip in reversed(self.guards):
            try:
                self.guard(ip, "off")
            except Exception:
                failed.append(ip)
        self.pkg.unlink(missing_ok=True)
        require(not failed, "临时出口限制未确认撤销 " + ",".join(failed))
        return {"清理": "本轮网络规则及临时测试工具已清理"}

    def run(self):
        stage = self.report.stage
        try:
            try:
                stage("preflight", self.preflight)
                stage("download", self.download)
                stage("integrity", self.integrity)
                stage("prepare", self.prepare)
                stage("plan", self.plan)
                stage("isolate", self.isolate)
                stage("remove-worker", self.remove)
                stage("reinstall", self.reinstall)
                stage("add-worker", self.add)
                stage("verify", self.verify)
                stage("components", lambda: checks.components(self.master, self.worker))
                stage("nfs", self.nfs)
                stage("health", self.health)
            finally:
                stage("cleanup", self.cleanup)
        except BaseException:
            self.report.data["result"] = "FAIL"
            raise
        else:
            self.report.data["result"] = "PASS"
        finally:
            self.report.data["end"] = now()
            self.report.save()
            print("验收报告", self.root / "report.md", flush=True)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--master-ip", required=True, type=host.ipv4)
    parser.add_argument("--worker-ip", required=True, type=host.ipv4)
    parser.add_argument("--expect-cluster-uid", required=True, help="即将销毁的 kube-system UID")
    parser.add_argument("--expect-node-uid", required=True, help="即将移除的 Worker UID")
    parser.add_argument("--version", required=True)
    parser.add_argument("--sha256", required=True, help="从可信来源获取的完整包 SHA256")
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--run-dir", type=Path, help="新建的任务目录，默认位于 /opt/sealos-release")
    parser.add_argument("--isolate", action="store_true", help="下载后临时限制两台机器的新公网连接")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--test-nfs", action="store_true", help="启用一次性本机隔离 NFS 服务")
    mode.add_argument("--nfs-server", type=host.ipv4, help="现有专用测试 NFSv4.1 地址")
    parser.add_argument("--nfs-share")
    parser.add_argument("--nfs-deb", type=Path, help="预置的临时 NFS 工具 deb，仅限 --test-nfs")
    a = parser.parse_args(argv)
    for uid in (a.expect_cluster_uid, a.expect_node_uid):
        require(re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", uid), "UID 格式错误")
    require(a.master_ip != a.worker_ip and a.expect_cluster_uid != a.expect_node_uid, "目标不能重复")
    require(re.fullmatch(r"v\d+\.\d+\.\d+", a.version) and re.fullmatch("[a-f0-9]{64}", a.sha256)
            and 1 <= a.jobs <= 64, "版本、SHA256 或并发数不合法")
    if a.nfs_server:
        require(not a.nfs_deb and re.fullmatch(r"/[A-Za-z0-9._/-]*", a.nfs_share or "")
                and ".." not in Path(a.nfs_share).parts, "需要有效的 --nfs-share 共享路径")
    else:
        require(a.nfs_share is None, "--test-nfs 不接受 --nfs-share")
    return a


def main():
    a = arguments()
    host.linux()
    os.environ.update(PYTHONDONTWRITEBYTECODE="1", DEBIAN_FRONTEND="noninteractive")
    os.umask(0o077)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    with open("/run/sealos-roundtrip.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = a.run_dir or Path("/opt/sealos-release") / ("run-" + secrets.token_hex(8))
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
        report = Report(path, a)
        Workflow(a, report).run()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("未通过", str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
              file=sys.stderr)
        sys.exit(1)
