"""Offline reset, audited expansion and an explicit single-then-expand rehearsal."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tarfile
import threading

import acceptance as checks
import access
import cluster as c
import fresh
import offline as host
import official
import rejoin
import roundtrip as rt
from offline import require, digest, read

UID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
CONTROLS = ("etcd", "kube-apiserver", "kube-scheduler", "kube-controller-manager")


def save(path, value):
    rt.atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def bundle(root):
    """Allowlisted, small, system-generated evidence only. No keys, kubeconfigs or media."""
    names = {"report.md", "state.json", "manifest.json", "continuity.jsonl"}
    names.update(s + ".json" for s in ("before", "after", "final", "components", "nfs", "health", "ingress"))
    names.update(s + ".log" for s in (
        "before-hosts", "inventory", "before-worker", "remove-plan", "remove-worker", "reset-plan", "reset",
        "hosts", "egress", "master-check", "install", "verify", "check", "add-worker", "add-master", "add-plan", "nfs"))
    secret = re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b[a-z0-9]{6}\.[a-z0-9]{16}\b|"
                        rb"client-key-data:|kubeadm\s+join\s+\d+|\b(?:password|bearer|token)[=: ]+[A-Za-z0-9/+]{8,}"
                        rb"|\b(?:ssh-ed25519|ssh-rsa) AAAA", re.I)
    target = root / "report.tar.gz"
    sums = []
    with tarfile.open(target, "x:gz") as archive:
        def put(name, data):
            header = tarfile.TarInfo(name)
            header.size, header.mode = len(data), 0o600
            archive.addfile(header, io.BytesIO(data))
        for group in ("", "reset", "precheck", "single", "expansion"):
            for name in sorted(names):
                path = root / group / name
                if not os.path.lexists(path):
                    continue
                require(path.resolve() == path and path.is_file() and path.stat().st_uid == os.geteuid()
                        and path.stat().st_nlink == 1 and path.stat().st_size <= 16 * 1024**2,
                        "报告文件路径或属主不可信")
                data = path.read_bytes()
                require(not secret.search(data), "报告中疑似包含敏感信息，已中止归档")
                relative = path.relative_to(root).as_posix()
                sums.append(hashlib.sha256(data).hexdigest() + "  " + relative + "\n")
                put(relative, data)
        put("SHA256SUMS", "".join(sums).encode("ascii"))
    target.chmod(0o600)
    sha = digest(target)
    rt.atomic(root / "report.tar.gz.sha256", sha + "  report.tar.gz\n")
    print("验收资料", target, "文件数", len(sums), "SHA256", sha, flush=True)


def protected_input(path):
    require(path.resolve() == path and path.is_dir(), "请使用无链接的本地介质目录")
    for tree in (*c.reset.TREES, host.STATE, host.KEY.parent, c.reset.JOURNAL):
        require(tree != path and tree not in path.parents, "输入介质必须位于清理范围之外")


class SplitReset(fresh.SingleMaster):
    """Build a private, disposable four-archive kit before invoking the normal reset."""

    def begin(self):
        self.preview = None
        self.report.data["mode"] = "split-reset-plan" if self.a.plan else "split-reset"

    def preflight(self):
        require(host.ENTRY and host.ENTRY.is_file(), "清理请使用经校验的 k8s.py")
        protected_input(self.a.offline_dir)
        require(shutil.disk_usage(self.root).free >= 5 * 1024**3, "清理任务目录至少需要 5 GiB 空闲")
        self.primary = read(*fresh.OS)
        require(self.primary == "ubuntu\n22.04\nx86_64", "分包清理需要 Ubuntu 22.04 x86_64 原 Master")
        if c.reset.JOURNAL.exists():
            require(self.a.expect_cluster_uid, "继续清理必须核对原 UID")
            self.uid = self.a.expect_cluster_uid
            self.pending = True
        else:
            self.pending = False
            self.uid, nodes = c.guard(self.master)
            require(set(nodes) == {self.master} and nodes[self.master]["role"] == "master",
                    "仅支持单 Master，请先按 UID 移除 Worker")
            require(not self.a.expect_cluster_uid or self.a.expect_cluster_uid == self.uid,
                    "原集群 UID 不匹配，未清理")
            if self.parent:
                checks.scope()
                checks.removed(self.parent.a, self.parent.original[self.master]["uid"])
            rejoin.precheck(self.master, self.uid, c.ssh)
        print("清理目标", self.master, "kube-system UID", self.uid, flush=True)
        return {"清理前 UID": self.uid}

    def reset_args(self):
        return self.cli("reset", "--expect-cluster-uid", self.uid,
                        *(["--allow-storage-loss"] if self.a.allow_storage_loss else []))

    def plan(self):
        require(c.kubernetes_image(self.kit / official.BASE) == c.K8S_IMAGE,
                "该集群镜像尚未通过清理工具校验，未执行删除")
        text = self.command("reset-plan", [*self.reset_args(), "--plan"])
        require(self.uid in text and ("仅预演" in text or "待清理残留" in text),
                "重置预演缺少匹配的 UID")
        print("仅预演，未删除集群。目标 UID", self.uid, flush=True)
        return {"预演": "清理范围及目标 UID 核对通过"}

    def erase(self):
        require(not self.a.plan, "预演不可清理")
        if not self.pending:
            require(not c.reset.JOURNAL.exists(), "预演后出现新的清理记录")
            self.preflight()
        out = self.command("reset", self.reset_args())
        require("reset 完成，主机已通过空环境检查" in out and self.uid in out,
                "重置未返回原 UID 或空环境证明")
        return {"清理": "已核对原 UID，Master 空环境检查通过"}

    def cleanup(self):
        if self.preview:
            self.preview.cleanup()
        return {"临时目录": "仅清除本次组装的清理工具，保留原始分包和报告"}

    def run(self):
        actions = [self.preflight, self.archive, self.integrity, self.plan]
        self.execute(actions if self.a.plan else actions + [self.erase])


def split_reset(args, parent=None):
    require(args.plan or args.expect_cluster_uid, "先 --plan，核对后传 --expect-cluster-uid")
    require(args.expect_cluster_uid is None or re.fullmatch(UID, args.expect_cluster_uid), "原集群 UID 格式错误")
    a = fresh.local_args(args.master_ip, args.offline_dir, args.run_dir, True)
    a.plan, a.expect_cluster_uid = args.plan, args.expect_cluster_uid
    a.allow_storage_loss = args.allow_storage_loss
    stages = ["preflight", "archive", "integrity", "plan"] + ([] if a.plan else ["reset"]) + ["cleanup"]
    job = (a, SplitReset, stages, "清理预演" if a.plan else "清理报告")
    return rt.subjob(parent, *job) if parent else rt.launch(*job)


def boot_digest(path=Path("/proc/sys/kernel/random/boot_id")):
    # A procfs read is not a regular archive read. Large buffers can fail with ENOMEM.
    with path.open("rb", buffering=0) as f:
        boot = f.read(64).strip()
    require(re.fullmatch(UID, boot.decode("ascii")), "无法读取有效的主机启动标识")
    return hashlib.sha256(boot).hexdigest()


def snapshot(master, base, uid, reference=None):
    cluster, nodes = c.guard(master, base)
    require(cluster == uid and all(n["ready"] for n in nodes.values()), "集群 UID 改变或节点尚未就绪")

    def record(obj):
        return {k: obj["metadata"][k] for k in ("name", "uid", "creationTimestamp")}

    name = nodes[master]["name"]
    proof = {"kube-system": record(c.get("ns", "kube-system")),
             "Master": record(c.get("node", name)),
             "default": record(c.get("ns", "default")),
             "kubernetes-svc": record(c.get("svc", "kubernetes", "-n", "default"))}
    for comp in CONTROLS:
        pod = c.get("pod", comp + "-" + name, "-n", "kube-system")
        statuses = pod["status"]["containerStatuses"]
        require(statuses and all(x["ready"] for x in statuses), comp + " 容器未就绪")
        proof[comp] = dict(record(pod), containers=[
            dict(id=x["containerID"], started=x["state"]["running"]["startedAt"],
                 restarts=x["restartCount"]) for x in statuses])
    proof["cluster-ca-sha256"] = digest(Path(c.CA))
    proof["boot-id-sha256"] = boot_digest()
    require(proof["kube-system"]["uid"] == uid and proof["Master"]["uid"] == nodes[master]["uid"],
            "快照采集期间集群身份发生变化")
    if reference:
        changed = [name for name in proof if proof[name] != reference["proof"].get(name)]
        require(not changed, "控制面身份或容器状态发生变化 " + ", ".join(changed))
        require(all(ip in nodes and nodes[ip]["uid"] == n["uid"] for ip, n in reference["nodes"].items()),
                "原节点 UID 发生变化")
    return {"utc": utc(), "proof": proof, "nodes": {
        ip: {k: n[k] for k in ("name", "uid", "role", "ready")} for ip, n in nodes.items()}}


class Continuity:
    """Sample the live API, not Clusterfile, while Sealos is changing the member list."""

    def __init__(self, master, ref, path):
        self.master, self.ref, self.path = master, ref["proof"], path
        self.stop = threading.Event()
        self.count = 0
        self.last = None
        self.members = {ip: n["uid"] for ip, n in ref["nodes"].items()}

    def take(self):
        uid = c.get("ns", "kube-system")["metadata"]["uid"]
        api = c.get("pod", self.ref["kube-apiserver"]["name"], "-n", "kube-system")["metadata"]["uid"]
        nodes = {ip: dict(uid=n["uid"], ready=n["ready"]) for ip, n in c.inventory().items()}
        row = dict(utc=utc(), cluster=uid, apiserver=api, nodes=nodes)
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")
        require(uid == self.ref["kube-system"]["uid"] and api == self.ref["kube-apiserver"]["uid"]
                and nodes.get(self.master) == dict(uid=self.ref["Master"]["uid"], ready=True),
                "扩容采样时原控制面或集群 UID 改变、Master 未就绪")
        require(all(ip in nodes and nodes[ip]["uid"] == prev for ip, prev in self.members.items()),
                "采样期间节点被替换")
        self.members.update({ip: n["uid"] for ip, n in nodes.items()})
        stage = tuple(sorted((ip, n["ready"]) for ip, n in nodes.items()))
        if self.last != stage:
            print("UID 采样", uid, "节点", stage, flush=True)
            self.last = stage
        self.count += 1

    def monitor(self):
        while not self.stop.wait(5):
            self.take()

    def record(self, mutation):
        self.take()
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(self.monitor)
            try:
                result = mutation()
            finally:
                self.stop.set()
            job.result()
        self.take()
        return result


def managed(args):
    """Keep multi-node and busy-cluster paths available without running test workloads."""
    test = getattr(args, "test_nfs", False)
    advanced = test or args.isolate or args.run_dir
    require(not advanced or not (args.plan or args.basic),
            "--plan 或 --basic 不与 --test-nfs、--isolate、--run-dir 混用")
    if args.plan or args.basic:
        return False
    possible = args.action == "add-worker" and len(args.ips) == 1
    require(not test or possible, "跨节点 NFS 验收一次仅接收一个 Worker")
    # Auto-select only the dedicated first expansion from a completed
    # single-Master job. Fresh and roundtrip already own their own isolation.
    state = host.KIT.parent / "state.json"
    if possible and not test and host.KIT.name == "sealos-kit" and state.is_file():
        require(state.resolve() == state and state.stat().st_uid == 0
                and not state.stat().st_mode & 0o022, "单机安装记录路径或权限异常")
        d = json.loads(state.read_text())
        if d.get("mode") == "master-install" and d.get("result") == "PASS":
            host.linux()
            uid, nodes = c.guard(args.master_ip)
            if len(nodes) == 1:
                require(d["details"]["新集群 UID"] == uid, "首装报告 UID 不属于当前集群")
                args.test_nfs = True
                args.expect_cluster_uid = args.expect_cluster_uid or uid
                return True
    return bool(advanced)


def kit_manifest(kit):
    require(kit.resolve() == kit and kit.is_dir(), "请在正式安装保留的 sealos-kit 目录运行")
    files = {}
    for p in kit.rglob("*"):
        require(not p.is_symlink(), "工作目录含链接")
        if p.is_file():
            files[str(p.relative_to(kit))] = digest(p)
    require(host.ENTRY and files.get("k8s.py") == digest(host.ENTRY), "维护入口与本次运行脚本不一致")
    return files


class Expansion(fresh.Installer):
    """One component of the rehearsal or a standalone add-worker/add-master job."""

    def __init__(self, a, report):
        super().__init__(a, report)
        self.kit = a.kit
        self.base = self.kit / official.BASE
        self.full = a.test_nfs
        self.role = a.action[4:]
        self.targets = a.ips
        self.report.data.update(mode="expansion", targets=self.targets, role=self.role)
        self.report.data["details"]["目标"] = self.role + " " + ", ".join(self.targets)

    def begin(self):
        pass

    def cli(self, action, *args):
        require(digest(self.kit / "k8s.py") == self.files["k8s.py"], "扩容期间维护入口有变化")
        return fresh.SingleMaster.cli(self, action, *args)

    def artifact(self, name, values):
        save(self.root / (name + ".json"), dict(at=utc(), cluster_uid=self.uid, **values))
        return values

    def preflight(self):
        require(self.kit not in self.root.parents and self.root != self.kit, "报告必须放在 sealos-kit 之外")
        self.files = kit_manifest(self.kit)
        manifest = self.kit.parent / "manifest.json"
        if self.kit.name == "sealos-kit" and manifest.is_file() and (self.kit / official.LOCK).is_file():
            require(self.files == json.loads(manifest.read_bytes()), "单机安装目录与原始清单不匹配")
        self.uid, self.original = c.guard(self.master, self.base)
        require(not self.a.expect_cluster_uid or self.uid == self.a.expect_cluster_uid, "扩容前集群 UID 不匹配")
        require(not set(self.targets).intersection(self.original) and len(set(self.targets)) == len(self.targets)
                and all(n["ready"] for n in self.original.values()), "新增节点重复或原集群未就绪")
        require(not list(host.STATE.glob("*.pending.json")) and not c.reset.JOURNAL.exists(),
                "有未完成的集群操作，先核对安装和扩容记录")
        if self.full:
            require(set(self.original) == {self.master} and self.role == "worker" and len(self.targets) == 1,
                    "完整验收仅支持单机加一台 Worker")
            try:
                checks.scope()
            except RuntimeError as exc:
                raise RuntimeError(f"{exc}。有业务或存储时，请用 --basic 仅扩容，不使用临时 NFS") from exc
            require(self.files.get("tools/" + host.NFS_DEB) == host.NFS_SHA, "缺少离线 NFS 验收工具")
        self.ref = snapshot(self.master, self.base, self.uid)
        save(self.root / "before.json", self.ref)
        print("扩容前单机 UID" if self.full else "扩容前集群 UID", self.uid, flush=True)
        self.master_uid = self.original[self.master]["uid"]
        return {"扩容前集群 UID": self.uid, "原 Master UID": self.master_uid,
                "单文件 SHA256": self.files["k8s.py"], "维护入口": str(self.kit / "k8s.py")}

    def trust(self):
        result = {}
        require(c.guard(self.master, self.base) == (self.uid, self.original), "授权前原始集群已变化")
        for ip in self.targets:
            if os.path.lexists(rejoin.location(ip)):
                require(self.role == "worker" and not self.a.bootstrap_key, "临时凭据仅供原 Worker 重新加入")
                bridge = rejoin.for_fresh(self.master, ip, None)
                if self.parent:
                    require(bridge["cluster"] == self.parent.a.expect_cluster_uid
                            and bridge["uid"] == self.parent.a.expect_node_uid
                            and bridge["machine"] == self.parent.original[ip]["machine"],
                            "重加凭据与本次已清理主机不匹配")
                if self.a.host_fingerprint:
                    key = rejoin.location(ip) / "identity"
                    scanned = access.verified_host(ip, key, self.a.host_fingerprint)
                    require(access.already_known(host.KEY.parent / "known_hosts", ip, scanned), "Worker 指纹变化")
                rejoin.consume(self.master, ip, c.ssh)
                current = checks.key_state(ip)[0]
                result["原部署公钥 " + ip] = "、".join(bridge["retire"])
                result["新部署公钥 " + ip] = current
                result["SSH " + ip] = "已独立登录，移除临时凭据及匹配的历史授权，其他授权未改变"
            elif self.a.bootstrap_key:
                access.bootstrap(self.master, ip, self.a.bootstrap_key, self.a.host_fingerprint, c.ssh, c.append_line)
                result["SSH " + ip] = "已核对目标指纹并按来源授权"
            else:
                require(not self.a.host_fingerprint, "新机需同时提供 --bootstrap-key 和 --host-fingerprint")
                require(checks.remote(ip, "id", "-u") == "0", "请提供目标初始登录密钥与主机指纹")
                result["SSH " + ip] = "使用已核实的部署私钥与主机信任记录"
            # Before staging or changing the target, validate a new, independent
            # connection. Do not trust the local SSH agent or a reused session.
            machine = checks.remote(ip, "cat", "/etc/machine-id")
            require(re.fullmatch("[a-f0-9]{32}", machine)
                    and all(machine != node["machine"] for node in self.original.values()),
                    "目标机器不是独立主机")
            rejoin.verify(dict(ip=ip, machine=machine), c.ssh, host.KEY)
            if self.parent:
                require(machine == self.parent.original[ip]["machine"], "Worker 实机身份已变化")
            elif self.role == "worker" and "新部署公钥 " + ip not in result:
                retired = rejoin.reconcile(self.master, ip, machine, c.ssh)
                result["SSH 轮换 " + ip] = f"复验当前密钥，回收 {len(retired)} 条同来源历史部署授权"
        if self.full:
            fresh.Fresh.nfs_prerequisites(self, lambda *cmd: checks.remote(self.worker, *cmd))
        return result

    def isolate(self):
        for ip in (self.master, *self.targets):
            self.guard(ip, "check")
        for ip in (self.master, *self.targets):
            self.guards.append(ip)
            self.guard(ip, "on")
            self.guard(ip, "probe")
        print("公网隔离已实测", *self.guards, flush=True)
        return {"公网隔离开始": rt.now() + " " + "、".join(self.guards)}

    def add_command(self):
        return self.cli(self.a.action, "--ips", *self.targets, "--basic", "--expect-cluster-uid", self.uid)

    def plan(self):
        output = self.command("add-plan", [*self.add_command(), "--plan"])
        require("sealos add --cluster default" in output, "扩容预演未返回加入命令")
        return {"扩容预演": "通过，已验证目标系统、离线依赖和到原控制面的连接"}

    def match(self):
        uid, nodes = c.guard(self.master, self.base)
        require(uid == self.uid and set(nodes) == set(self.original).union(self.targets)
                and all(nodes[k] == n for k, n in self.original.items())
                and all(nodes[ip]["role"] == self.role and nodes[ip]["ready"] for ip in self.targets),
                "原节点、UID、节点清单或角色异常")
        return nodes

    def add(self):
        require(c.guard(self.master, self.base) == (self.uid, self.original), "扩容前集群身份变化")
        for ip in self.guards:
            self.guard(ip, "probe")
        samples = Continuity(self.master, self.ref, self.root / "continuity.jsonl")
        output = samples.record(lambda: self.command(self.a.action, self.add_command()))
        require("离线镜像已核验，允许 kubelet 启动" in output, "缺少镜像核验记录")
        self.joined = self.match()
        require(samples.members == {ip: n["uid"] for ip, n in self.joined.items()},
                "扩容末次采样节点与当前节点不一致")
        self.after = snapshot(self.master, self.base, self.uid, self.ref)
        save(self.root / "after.json", self.after)
        print("扩容完成，集群 UID 保持不变", self.uid, "采样", samples.count, flush=True)
        result = {"扩容后集群 UID": self.uid, "保持不变的 Master UID": self.master_uid,
                  "扩容后节点": len(self.joined), "UID 采样次数": samples.count,
                  "扩容双向请求": rt.network_result(output, 12 * len(self.targets)),
                  "ctr/crictl 退避次数": output.count("正在写入，等待后重试")}
        result.update({self.role + " UID " + ip: self.joined[ip]["uid"] for ip in self.targets})
        return result

    def verify(self):
        self.match()
        if self.full:
            self.command("check", self.cli("check", "--worker-ip", self.worker))
            return super().verify()
        self.command("verify", self.cli("verify"))
        return {"集群复查": "原节点与新节点就绪，集群 UID 不变"}

    def components(self):
        self.match()
        result = checks.components(self.master, self.worker, self.base)
        expected = host.sealos_binary_sha(base=self.base)
        require(digest(Path(shutil.which("sealos"))) == expected, "已安装的 Sealos 与离线归档不匹配")
        result["Sealos 程序 SHA256"] = expected
        result.update(checks.runtime_images(self.master, self.worker, self.base))
        return self.artifact("components", result)

    def nfs(self):
        nodes = self.match()
        # An expansion reuses a kit rather than staging a full archive.
        self.fixture_origin = ("Linux 依赖包 deb/nfs-check，分包首装后保存在 tools/"
                               if self.parent else "本地维护目录 tools/")
        result = self.prepare()
        result.update(super().nfs())
        text = (self.root / "nfs.log").read_text()
        required = ["NFS CSI Bound pvc-", "NFS CSI writer " + nodes[self.master]["name"] + " 随机标记一致",
                    "NFS CSI reader-0 " + nodes[self.worker]["name"] + " 随机标记一致",
                    "NFS backend empty", "NFS fixture stopped, no mounts or listeners"]
        require(all(value in text for value in required), "NFS 跨节点读写或后端回收证明不完整")
        hashes = re.findall(r"^NFS CSI (?:writer|reader-0) \S+ 随机标记一致 Succeeded exit=0 SHA256 "
                            r"([0-9a-f]{64})$", text, re.M)
        require(len(hashes) == 2 and hashes[0] == hashes[1], "NFS 任务退出状态或标记摘要不一致")
        host.run("bash", "-ec", checks.PORT_CHECK)
        checks.remote(self.worker, "bash", "-ec", checks.PORT_CHECK)
        self.artifact("nfs", dict(volume_request="32 MiB RWX", resources_reclaimed=True,
                                  marker_sha256=hashes[0], writer=nodes[self.master]["name"],
                                  reader=nodes[self.worker]["name"],
                                  evidence=[s for s in text.splitlines() if s.startswith("NFS ")]))
        result["NFS 任务"] = "writer 和 reader-0 均 Succeeded，退出码 0，标记 SHA256 " + hashes[0]
        return result

    def health(self):
        self.match()
        probe = checks.ingress_readiness()
        self.artifact("ingress", probe)
        result = checks.health(self.master, self.uid, self.base)
        events = [dict(reason=e["reason"], name=e["involvedObject"]["name"],
                       last=e.get("lastTimestamp") or e.get("eventTime") or e["metadata"]["creationTimestamp"])
                  for e in checks.items("events", "-A", "--field-selector", "type=Warning")]
        self.artifact("health", dict(health=result, warn_events=events))
        require(not result["最近 120 秒 Warning 事件"] and result["容器累计重启计数"] == "0",
                "近期仍有告警或系统容器已重启，请核对 health.json，勿重复加节点")
        worker_name = self.joined[self.worker]["name"]
        lvscare = c.get("-n", "kube-system", "pod", "kube-sealos-lvscare-" + worker_name)
        require(all(t["ready"] and not t["restartCount"] for t in lvscare["status"]["containerStatuses"]),
                "lvscare 未就绪或重启")
        checks.remote(self.worker, "bash", "-ec", """
if grep -F '# sealos-join.' /etc/hosts; then exit 1; fi
test ! -e /etc/kubernetes/admin.conf
test ! -e /root/.kube/config
test ! -e /run/systemd/system/kubelet.service.d/91-sealos-bootstrap-dns.conf
test -z "$(find /var/tmp -maxdepth 1 -name 'sealos-join.*' -print)"
""")
        records = checks.remote(self.worker, "getent", "ahostsv4", self.joined[self.worker]["name"])
        require(self.worker in {s.split()[0] for s in records.splitlines() if s.strip()},
                "Worker 本机名未解析到预期内网地址，请核对主机名、NSS 和 DNS")
        log = (self.root / "add-worker.log").read_text(errors="replace")
        notes = []
        for key, label in (("using default rootfs kubeadm config", "Sealos 使用默认 kubeadm 配置"),
                           ("[WARNING Hostname]", "kubeadm 主机名告警"),
                           ("DEPRECATION:", "运行时打印配置弃用提示")):
            if key in log:
                notes.append(label)
        return dict(probe, **result, **{"历史 Warning 记录": len(events), "lvscare": "Ready，重启计数 0",
                    "节点本机名": "临时映射已清理，NSS 已复核目标 IP",
                    "上游工具提示": "、".join(notes) or "无上述提示"})

    def final(self):
        require(self.match() == self.joined, "终检时节点发生变化")
        require(kit_manifest(self.kit) == self.files, "扩容过程中离线文件发生变化")
        require(not list(host.STATE.glob("*.pending.json")), "存在未完成的集群任务")
        final = snapshot(self.master, self.base, self.uid, self.after)
        save(self.root / "final.json", final)
        for ip in self.guards:
            self.guard(ip, "probe")
        print("核对通过，原节点、集群 UID 和控制面 10 项记录一致", self.uid, flush=True)
        return {"终检集群 UID": self.uid,
                "身份连续性": "扩容前、扩容后与终检的 10 项记录一致，含控制面容器、CA 和启动标识",
                "隔离终检": "已逐主机复测临时出口规则"}

    def finish_offline(self):
        # final() owns the probes. Unlike a fresh installation this is not a 15-stage job.
        pass

    def run(self):
        actions = [self.preflight, self.trust, self.isolate, self.plan, self.add, self.verify]
        if self.full:
            actions += [self.components, self.nfs, self.health]
        self.execute(actions + [self.final])


def expand(args, parent=None):
    require(args.ips and len(args.ips) == len(set(args.ips)) and args.master_ip not in args.ips,
            "扩容目标重复或包含本机")
    require(not args.expect_cluster_uid or re.fullmatch(UID, args.expect_cluster_uid), "预期集群 UID 格式错误")
    if args.bootstrap_key or (args.host_fingerprint and not parent):
        require(len(args.ips) == 1 and args.host_fingerprint
                and (args.bootstrap_key or os.path.lexists(rejoin.location(args.ips[0]))),
                "首次登录需单个目标、--bootstrap-key 和 --host-fingerprint")
    args.test_nfs = getattr(args, "test_nfs", False)
    require(not args.test_nfs or (len(args.ips) == 1 and args.action == "add-worker"),
            "NFS 验收需要一个 Worker")
    args.kit = parent.root / "single/sealos-kit" if parent else host.KIT
    if args.run_dir:
        require(re.fullmatch(r"/[A-Za-z0-9._/-]+", str(args.run_dir)) and args.kit not in args.run_dir.parents,
                "扩容报告需使用维护目录之外的全新绝对路径")
    args.worker_ip = args.ips[0] if args.action == "add-worker" else None
    args.isolate, args.separate, args.archive = True, True, None
    args.nfs_deb = args.nfs_server = args.nfs_share = None
    args.version, args.sha256 = "原地扩容", ""
    stages = ["preflight", "trust", "isolate", "plan", args.action, "verify"]
    if args.test_nfs:
        stages += ["components", "nfs", "health"]
    job = (args, Expansion, stages + ["identity", "cleanup"], "离线扩容验收")
    return rt.subjob(parent, *job) if parent else rt.launch(*job)


class StorageVerification(Expansion):
    """Repeat the same disposable NFS check without joining or replacing any node."""

    def __init__(self, args, report):
        super().__init__(args, report)
        self.role = "worker"
        report.data.update(mode="nfs-verify", role=self.role)
        report.data["details"]["目标"] = "现有 Worker " + self.worker

    def preflight(self):
        require(self.kit not in self.root.parents and self.root != self.kit, "报告须位于维护目录之外")
        self.files = kit_manifest(self.kit)
        require(self.files.get("tools/" + host.NFS_DEB) == host.NFS_SHA, "缺少离线 NFS 验收工具")
        self.uid, self.original = c.guard(self.master, self.base)
        require(set(self.original) == {self.master, self.worker} and self.original[self.worker]["role"] == "worker"
                and self.original[self.master]["role"] == "master"
                and all(n["ready"] for n in self.original.values()), "仅支持原 Master 和原 Worker 均就绪的双机集群")
        require(not list(host.STATE.glob("*.pending.json")) and not c.reset.JOURNAL.exists(),
                "有未完成的集群任务，不能启动 NFS 复验")
        checks.scope()
        rejoin.verify(self.original[self.worker], c.ssh, host.KEY)
        fresh.Fresh.nfs_prerequisites(self, lambda *cmd: checks.remote(self.worker, *cmd))
        self.ref = snapshot(self.master, self.base, self.uid)
        save(self.root / "before.json", self.ref)
        return {"集群 UID": self.uid, "单文件 SHA256": self.files["k8s.py"]}

    def final(self):
        self.match()
        checks.scope()
        require(self.files == kit_manifest(self.kit), "复验期间维护目录已变化")
        save(self.root / "final.json", snapshot(self.master, self.base, self.uid, self.ref))
        for ip in self.guards:
            self.guard(ip, "probe")
        return {"终检集群 UID": self.uid, "控制面": "两次快照身份未变"}

    def run(self):
        self.execute([self.preflight, self.isolate, self.nfs, self.final])


def verify_storage(a):
    require(a.worker_ip != a.master_ip, "Master 与 Worker 不能相同")
    a.kit, a.ips = host.KIT, [a.worker_ip]
    if a.run_dir:
        require(a.kit not in a.run_dir.parents and re.fullmatch(r"/[A-Za-z0-9._/-]+", str(a.run_dir)),
                "验收目录须为维护目录之外的全新绝对路径")
    a.isolate, a.separate, a.archive, a.nfs_deb = True, True, None, None
    a.version, a.sha256 = "原集群", ""
    return rt.launch(a, StorageVerification, ["preflight", "isolate", "nfs", "identity", "cleanup"],
                     "跨节点 NFS 复验")


class Rehearsal(fresh.Rebuild):
    """One command. The original UID authorizes removal, the *new* UID must survive expansion."""

    def __init__(self, args, report):
        super().__init__(args, report)
        report.data["mode"] = "single-expand-plan" if args.plan else "single-then-expand"

    def begin(self):
        pass

    def guard_ssh(self, ip, cmd, action):
        return rt.Workflow.guard_ssh(self, ip, cmd, action)

    def preflight(self):
        protected_input(self.a.offline_dir)
        self.verify_live()
        require(shutil.disk_usage(self.root).free >= 12 * 1024**3, "请预留至少 12 GiB 的独立工作空间")
        official.scan(self.a.offline_dir, split_only=True)

    def plan(self):
        self.removal = self.cli("remove-worker", "--ip", self.worker, "--prepare-rejoin")
        out = self.command("remove-plan", [*self.removal, "--plan"])
        require(self.a.expect_node_uid in out and "已核实重加目标" in out, "Worker 移除预演未通过")
        for ip in (self.master, self.worker):
            self.guard(ip, "check")
        print("双机及清理前介质预检通过，未更改集群成员", flush=True)
        return {"清理前预演": "主机、部署密钥、出口隔离和移除范围通过，未执行删除"}

    def isolate(self):
        require(not self.a.plan and checks.preflight(self.a) == self.original, "清理前身份发生变化")
        self.enable_guards()
        print("双机公网出口已阻断，保留私网连接与管理应答", flush=True)
        return {"隔离开始": rt.now() + " 先隔离，再移除 Worker，持续到终检完成"}

    def remove(self):
        require(checks.preflight(self.a) == self.original and digest(Path(c.CA)) == self.old_ca
                and checks.key_state(self.worker) == self.old_key, "移除前集群身份或 SSH 授权变化")
        text = self.command("remove-worker", [*self.removal, "--expect-node-uid", self.a.expect_node_uid])
        checks.removed(self.a, self.original[self.master]["uid"])
        self.bridge = rejoin.load(self.master, self.worker)
        require(self.bridge.get("cluster") == self.a.expect_cluster_uid
                and self.bridge["uid"] == self.a.expect_node_uid and self.old_key[0] in self.bridge["retire"],
                "临时重加授权不匹配，停止清理")
        return {"移除 Worker": "确认集群仅余原 Master，限时重加授权实测可用",
                "Worker 历史日志": next((s for s in text.splitlines() if s.startswith("已清理 lvscare ")), "见移除日志")}

    def reset_master(self):
        print("reset --offline-dir", self.a.offline_dir, flush=True)
        args = argparse.Namespace(master_ip=self.master, offline_dir=self.a.offline_dir,
                                  run_dir=self.root / "reset", plan=False, allow_storage_loss=False,
                                  expect_cluster_uid=self.a.expect_cluster_uid)
        result = split_reset(args, self)
        require(result["details"]["清理前 UID"] == self.a.expect_cluster_uid, "清理报告原 UID 不符")
        return {"清理 Master": "四分包 reset 通过，原主机已通过空环境检查"}

    def single_check(self):
        print("install --offline-dir", self.a.offline_dir, "--check-only", flush=True)
        data = fresh.single_master(self.master, self.a.offline_dir, self.root / "precheck",
                                   check_only=True, parent=self)
        require(data["details"]["单文件 SHA256"] == self.files["k8s.py"], "预检脚本发生变化")
        return {"首装条件": "空机预检 6/6", "预检报告": str(self.root / "precheck/report.md")}

    def single(self):
        print("install --offline-dir", self.a.offline_dir, flush=True)
        data = fresh.single_master(self.master, self.a.offline_dir, self.root / "single", parent=self)
        details = data["details"]
        self.uid = details["新集群 UID"]
        base = self.root / "single/sealos-kit" / official.BASE
        uid, nodes = c.guard(self.master, base)
        require(uid == self.uid and uid != self.a.expect_cluster_uid and digest(Path(c.CA)) != self.old_ca
                and set(nodes) == {self.master} and c.match(self.original[self.master], nodes[self.master])
                and nodes[self.master]["uid"] == details["Master UID"] != self.original[self.master]["uid"]
                and nodes[self.master]["ready"], "未确认新单机集群的身份、主机和证书")
        self.master_uid = details["Master UID"]
        print("单机首装完成，扩容基准 UID", self.uid, "Master", self.master_uid, flush=True)
        return {"首装": "8/8，一个 Ready Master", "单机集群 UID": self.uid,
                "单机 Master UID": self.master_uid, "单机 K9s": details["K9s 只读视图"],
                "单机网络": details["首装网络请求"], "首装报告": str(self.root / "single/report.md")}

    def expand(self):
        print("add-worker --ips", self.worker, "--isolate --test-nfs", flush=True)
        args = argparse.Namespace(action="add-worker", master_ip=self.master, ips=[self.worker],
                                  run_dir=self.root / "expansion", test_nfs=True, bootstrap_key=None,
                                  host_fingerprint=self.a.host_fingerprint, expect_cluster_uid=self.uid)
        data = expand(args, self)
        details = data["details"]
        nodes = checks.rejoined(self.a, self.uid, self.old_key, self.original)
        require(self.uid == details["扩容前集群 UID"] == details["扩容后集群 UID"] == details["终检集群 UID"]
                and nodes[self.master]["uid"] == self.master_uid == details["原 Master UID"],
                "单机到双机身份发生变化")
        return {**{k: val for k, val in details.items() if k not in ("任务目录", "标准输入", "主进程只读 API 重试次数")},
                "扩容报告": str(self.root / "expansion/report.md"),
                "新 CA 文件 SHA256": digest(Path(c.CA)), "新 Worker UID": nodes[self.worker]["uid"],
                "清理与扩容边界": "清理旧集群后生成新 UID，此后单机扩至双机，集群及原 Master UID 均未改变"}

    def cleanup(self):
        if self.report.data["stages"].get("expand", {}).get("result") == "PASS":
            for ip in self.guards:
                self.guard(ip, "probe")
            checks.scope()
            self.report.data["details"]["隔离终检"] = rt.now() + " 双机公网拦截实测通过"
        return {"执行方式": "预演，不改成员或隔离" if self.a.plan else "单文件，无交互，各变更调用仅执行一次"}

    def run(self):
        actions = [self.preflight, self.prepare_media, self.plan]
        if not self.a.plan:
            actions += [self.isolate, self.remove, self.reset_master, self.single_check, self.single, self.expand]
        self.execute(actions)


def rehearse(a):
    stages = ["preflight", "media", "plan"]
    if not a.plan:
        stages += ["isolate", "remove-worker", "reset", "single-check", "install", "expand"]
    return rt.launch(a, Rehearsal, stages + ["cleanup"], "清理前预演" if a.plan else "单机首装和扩容验收")
