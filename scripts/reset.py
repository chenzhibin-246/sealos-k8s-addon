"""Guarded, local-only teardown for this kit's dedicated, single-master Jammy host."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tempfile

import k9s_tool
import offline as host
from offline import KEY, KIT, STATE, digest, read, require, run
import reset_network

JOURNAL = Path("/var/lib/sealos-k8s-reset")
AUDIT = Path("/opt/sealos-preflight/reset-audit")
ORIGIN = STATE / "host-before.json"
PACKAGES = {"conntrack", "keyutils", "libnfsidmap1", "nfs-common", "rpcbind", "socat"}
BINARIES = {
    "/usr/local/bin/helm": "0e3c20f221b74285e0db235e1837af340dd0957528dc701cffc26b2f8cc42fdd",
    "/usr/local/bin/k9s": k9s_tool.BINARY_SHA,
}
SYSCTLS = ("net.ipv4.ip_forward", "net.ipv4.ip_local_port_range")
TREES = tuple(map(Path, (
    "/opt/cni", "/opt/containerd", "/etc/cni", "/etc/kubernetes", "/etc/containerd",
    "/var/lib/kubelet", "/var/lib/etcd", "/var/lib/sealos", "/var/lib/containerd",
    "/var/lib/containers/storage", "/var/lib/cni", "/var/log/pods", "/var/log/containers",
    "/var/log/kubernetes", "/root/.kube/cache", "/root/.sealos/default", "/root/.sealos/logs",
    "/run/cilium", "/run/containers/storage", "/run/containerd",
    "/root/.local/state/k9s/clusters/kubernetes", "/root/.local/share/k9s/clusters/kubernetes",
)))
CONTAINERS = {
    "policy.json": "299e0cf739f9fb7a20b7526990b2bb7cf09afc27ecca0559c90bb34e0d1ed99a",
    "registries.conf": "e50ad911760084732c04f66caef028f3bf15c10d8f4f4beb380002848b2061b9",
    "storage.conf": "8ea7e3b49ec9648b8bc8995c6b50bab02ea7ac2e2e469456b70e112c689ae33b",
}


def package_versions():
    rows = read("dpkg-query", "-W", r"-f=${Package} ${db:Status-Status} ${Version}\n")
    return {name: version for name, status, version in
            (row.split() for row in rows.splitlines() if len(row.split()) == 3)
            if status == "installed" and name in PACKAGES}


SEALOS_PATH = "/usr/local/bin/sealos"


def verified_tools():
    return {**BINARIES, SEALOS_PATH: host.sealos_binary_sha()}


def baseline(ip):
    """Only restore resources the installer took over. Keep pre-existing dependencies."""
    if not Path("/usr/bin/dpkg-query").is_file():
        return None
    return {"ip": ip, "packages": sorted(package_versions()),
            "present": [p for p in (*BINARIES, SEALOS_PATH, str(KEY), str(host.SYSCTL), "/etc/containers")
                        if Path(p).exists()],
            "sysctl": {k: read("sysctl", "-n", k) for k in SYSCTLS}}


def legacy_packages(history, directory):
    # APT records Install separately from Upgrade. Only accept the kit's local transaction.
    entries = history.split("\n\n")
    for entry in reversed(entries):
        cmd = re.search(r"^Commandline: (.*)$", entry, re.M)
        if not cmd or "--no-download" not in cmd[1] or f" install {directory}/" not in cmd[1]:
            continue
        new = re.search(r"^Install: (.+)$", entry, re.M)
        return dict(re.findall(r"([\w.+-]+):amd64 \(([^, )]+)", new[1])) if new else {}
    return {}


def plan_packages(before):
    debs = sorted((host.DEPS / "packages").glob("*.deb"))
    versions = dict(read("dpkg-deb", "--show", "--showformat=${Package} ${Version}", d)
                    .split() for d in debs)
    require(PACKAGES <= versions.keys(), "缺少重装所需的六个 Ubuntu 软件包")
    installed = package_versions()
    if before is not None:
        owned = {n: v for n, v in installed.items() if n not in before["packages"]}
    else:
        log = Path("/var/log/apt/history.log")
        owned = legacy_packages(log.read_text() if log.exists() else "", host.DEPS / "packages")
    return sorted(n for n in installed if installed[n] == owned.get(n) == versions[n])


def check_purge(names):
    if names:
        sim = read("apt-get", "--simulate", "purge", *names)
        actions = re.findall(r"^(Purg|Remv|Inst) (\S+)", sim, re.M)
        require({n for _, n in actions} == set(names) and all(a == "Purg" for a, _ in actions),
                "APT 将改动其他软件，拒绝卸载")


def purge(names):
    require(set(names) <= PACKAGES, "待清理包不在允许列表")
    pending = sorted(set(names) & package_versions().keys())
    check_purge(pending)
    if pending:
        run("apt-get", "--no-download", "-y", "purge", *pending,
            env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
        require(not set(pending).intersection(package_versions()), "离线依赖未清理")
    for deb in (host.DEPS / "packages").glob("*.deb"):
        name = deb.name.split("_")[0]
        if name in names:
            for cached in Path("/var/cache/apt/archives").glob(name + "_*.deb"):
                if not cached.is_symlink() and digest(cached) == digest(deb):
                    cached.unlink()


def authorized_after(content, pub, ip):
    expected = f'from="{ip}",no-agent-forwarding,no-X11-forwarding {pub}'
    lines = content.splitlines(keepends=True)
    keep = [s for s in lines if s.strip() != expected]
    require(len(lines) == len(keep) + 1 and not any(pub.split()[1] in s for s in keep),
            "无法唯一匹配部署公钥")
    require(any(re.search(r"(?:^|\s)(?:ssh-|ecdsa-|sk-)\S+\s+\S+", s)
                for s in keep if not s.lstrip().startswith("#")), "不能移除最后一把 SSH 登录公钥")
    return "".join(keep)


def edit_ssh(ip, apply=False):
    pubfile = KEY.with_suffix(".pub")
    auth = KEY.parent / "authorized_keys"
    for p in (KEY, pubfile, auth):
        require(p.resolve() == p and p.is_file() and p.stat().st_uid == 0, f"异常 SSH 路径 {p}")
    pub = pubfile.read_text().strip()
    require(re.fullmatch(r"ssh-ed25519 \S+ sealos-default", pub) and
            read("ssh-keygen", "-y", "-P", "", "-f", KEY).split()[:2] == pub.split()[:2],
            "无法确认专用部署密钥")
    updates = {auth: authorized_after(auth.read_text(), pub, ip)}
    keys = [p.read_text().split()[:2] for p in Path("/etc/ssh").glob("ssh_host_*_key.pub")]
    for name in ("known_hosts", "known_hosts.old"):
        path = KEY.parent / name
        require(not path.is_symlink(), f"拒绝修改链接 {path}")
        if path.is_file():
            result = sp.run(["ssh-keygen", "-F", ip, "-f", path], text=True, capture_output=True)
            require(result.returncode in (0, 1) and not result.stderr, f"无法检查 {path}")
            matches = result.stdout.splitlines()
            updates[path] = "".join(s for s in path.read_text().splitlines(keepends=True)
                                    if not (s.strip() in matches and s.split()[1:3] in keys
                                            and "," not in s.split()[0]))
    if apply:
        for p, text in updates.items():
            if text != p.read_text():
                with tempfile.NamedTemporaryFile(mode="w", dir=p.parent, delete=False) as f:
                    f.write(text)
                os.replace(f.name, p)
        pubfile.unlink()
        KEY.unlink()
        print("已移除专用部署密钥与本机信任记录，保留其他登录密钥")


def check_paths(paths, mounted=()):
    for path in paths:
        require(path.is_absolute() and path.resolve() == path, f"拒绝清理重定向路径 {path}")
        require(not any(p == path or path in p.parents for p in mounted), f"目录仍有挂载 {path}")
        for source in (KIT, host.BASE.resolve()):
            require(source != path and path not in source.parents, f"离线包在清理范围内 {source}")


def inspect_host(ip):
    require(not (STATE / "bootstrap.pending.json").exists() and
            not (STATE / "add.pending.json").exists(), "尚有未完成的安装或扩容")
    for binary in ("apt-get", "dpkg-query", "crictl", "ctr", "nft", "iptables", "ip6tables",
                   "iptables-save", "ip6tables-save", "findmnt", "systemctl", "pgrep", "ss",
                   "ssh-keygen", "umount", "sysctl"):
        require(shutil.which(binary), f"缺少卸载工具 {binary}")
    require(not Path("/run/docker.sock").exists() and not Path("/run/podman/podman.sock").exists()
            and read("ctr", "ns", "ls", "-q", stderr=sp.DEVNULL) == "k8s.io",
            "发现其他容器运行环境，拒绝清理")
    require(not re.search(r"(?m)^nfs4?$", read("findmnt", "-rn", "-o", "FSTYPE")),
            "主机仍挂载 NFS，请先核实存储")
    # Before Sealos runs, allow only its normal runtime and sandbox mounts.
    mounts = [Path(name) for name in read("findmnt", "-rn", "-o", "TARGET").splitlines()
              if not name.startswith(("/run/containerd/io.containerd.", "/var/lib/kubelet/pods/",
                                      "/var/lib/containers/storage/overlay/"))
              and name not in ("/run/cilium/cgroupv2", "/var/lib/containers/storage/overlay")]
    check_paths((*TREES, STATE, AUDIT, KEY.parent, Path("/etc/containers"), Path("/root/.kube")),
                mounts)
    for name, allowed in {
        "/var/lib/sealos": {"data"}, "/root/.sealos": {"default", "logs"}, "/var/lib/sealos/data": {"default"},
        "/etc/cni/net.d": {"05-cilium.conflist"}, "/etc/containers": set(CONTAINERS),
        "/etc/containerd": {"certs.d", "config.toml"},
        "/etc/containerd/certs.d": {"sealos.hub:5000"},
        "/root/.kube": {"config", "cache"}, str(STATE): {"cluster.uid", ORIGIN.name},
    }.items():
        directory = Path(name)
        if directory.exists():
            require({p.name for p in directory.iterdir()} <= allowed, f"目录包含其他数据 {name}")
    storage = Path("/var/lib/containers/storage")
    images = json.loads((storage / "overlay-images/images.json").read_text())
    require(len(images) == 1 and images[0]["id"] ==
            "c7be39c0695f11940c856fa5e16c072a563d1303da4dddc2fb53041678a233bb",
            "本地存在其他容器镜像")
    for path in (storage / "overlay-containers").glob("*.json"):
        for obj in json.loads(path.read_text()):
            require(obj["image"] == images[0]["id"] and all(n.startswith("default-")
                    for n in obj["names"]), "发现非本集群容器")
    config = Path("/root/.kube/config")
    if config.exists():
        require(not config.is_symlink() and
                digest(config) == digest(Path("/etc/kubernetes/admin.conf")), "存在其他 kubeconfig")
    before = json.loads(ORIGIN.read_text()) if ORIGIN.exists() else None
    require(before is None or before["ip"] == ip, "部署前记录与主机 IP 不匹配")
    present = before["present"] if before else []
    for name, sha in verified_tools().items():
        p = Path(name)
        if p.exists():
            require(not p.is_symlink() and digest(p) == sha, f"现有程序不是包内版本 {p}")
    if str(KEY) not in present:
        edit_ssh(ip)
    if host.SYSCTL.exists():
        require(not host.SYSCTL.is_symlink() and host.SYSCTL.read_text() == host.FORWARD,
                "存在自定义转发配置")
    packages = plan_packages(before)
    check_purge(packages)
    print("保留离线交付目录", KIT, "移除本次新装依赖", packages, flush=True)
    return {"packages": packages, "present": present,
            "sysctl": before["sysctl"] if before else dict(zip(SYSCTLS, ["0", "32768 60999"]))}


def stopped():
    require(not Path("/etc/kubernetes/admin.conf").exists() and
            not Path("/etc/kubernetes/manifests/kube-apiserver.yaml").exists(),
            "原控制面配置仍存在")
    for service in ("kubelet", "containerd", "registry", "image-cri-shim"):
        result = sp.run(["systemctl", "is-active", "--quiet", service])
        require(result.returncode in (3, 4), f"服务仍活动或无法判断状态 {service}")
    for name in ("kubelet", "kube-proxy", "cilium-agent", "etcd", "containerd",
                 "containerd-shim", "kube-apiserver", "kube-scheduler"):
        require(sp.run(["pgrep", "-x", name], stdout=sp.DEVNULL).returncode == 1,
                f"进程仍运行 {name}")
    require(not re.search(r":(6443|2379|2380|10250|10257|10259|5000|80|443)\s",
                          read("ss", "-H", "-lnt")), "控制面、镜像仓库或 Ingress 仍在监听")


def reset_result(code, output):
    # The pinned original bundle returns 1 for expected CNI/Clusterfile leftovers.
    # Only hand off a confirmed Sealos success, never ignore a failed reset.
    failures = [s for s in output.splitlines() if s.startswith("[FAIL]")]
    known = code == 1 and len(failures) == 1 and failures[0].startswith("[FAIL] reset 后仍有残留：")
    require(((code == 0 and not failures) or known) and
            "succeeded in deleting current cluster" in output,
            "未确认 Sealos 已成功卸载，停止清理。检查 reset 日志")
    if known:
        print("原包检测到残留，继续执行专用清理", flush=True)


def remove_files(plan, audit):
    tools = verified_tools()
    paths = [p for p in (*TREES, audit) if p.exists() or p.is_symlink()]
    mounts = list(map(Path, read("findmnt", "-rn", "-o", "TARGET").splitlines()))
    check_paths([*paths, STATE], mounts)
    for path in paths:
        shutil.rmtree(path)
    present = plan["present"]
    for name, sha in tools.items():
        p = Path(name)
        if name not in present and p.exists():
            require(not p.is_symlink() and digest(p) == sha, f"拒绝删除更改的 {p}")
            p.unlink()
    if "/etc/containers" not in present:
        for name, sha in CONTAINERS.items():
            p = Path("/etc/containers", name)
            if p.exists() and not p.is_symlink() and digest(p) == sha:
                p.unlink()
    if str(host.SYSCTL) not in present:
        host.SYSCTL.unlink(missing_ok=True)
    cilium = Path("/etc/sysctl.d/99-zzz-override_cilium.conf")
    if cilium.exists() and not cilium.is_symlink() and digest(cilium) == (
            "913b9e2f42ff87e38d67ea2228702413bbe1d57147998806f74a6bcb162579d7"):
        cilium.unlink()
    for name in SYSCTLS:
        run("sysctl", "-w", f"{name}={plan['sysctl'][name]}")
    Path("/root/.kube/config").unlink(missing_ok=True)
    for p in (AUDIT, AUDIT.parent, Path("/root/.sealos"), Path("/root/.kube"),
              Path("/var/lib/containers"), Path("/run/containers"), Path("/etc/containers")):
        if p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    run("systemctl", "daemon-reload")
    run("systemctl", "is-active", "--quiet", "ssh")


def reset_command(ip, uid, allow_storage):
    cmd = ["bash", host.CHECK, "reset-k8s", "--bundle-dir", host.BUNDLE, "--master-ip", ip,
           "--expect-cluster-uid", uid, "--ssh-key", KEY]
    if allow_storage:
        cmd.append("--allow-storage-loss")
    return cmd


def finish(plan):
    uid, ip = plan["uid"], plan["identity"]["ip"]
    require(host.identity(ip) == plan["identity"], "未完成的清理属于另一台主机")
    marker = STATE / "cluster.uid"
    require(not marker.exists() or marker.read_text().strip() == uid, "禁止清理新集群")
    stopped()
    audit = AUDIT / plan["audit"]
    require(re.fullmatch(r"\d{8}T\d{6}Z-" + re.escape(uid), plan["audit"]), "审计目录异常")
    reset_network.cleanup(JOURNAL, plan["namespaces"])
    purge(plan["packages"])
    remove_files(plan, audit)
    if str(KEY) not in plan["present"] and KEY.exists():
        edit_ssh(ip, apply=True)
    for path in (marker, ORIGIN):
        path.unlink(missing_ok=True)
    if STATE.exists():
        STATE.rmdir()
    host.clean_host()
    stopped()
    for name in ("kubectl", "kubeadm", "crictl", "ctr", "containerd", "kubelet"):
        require(not shutil.which(name), f"仍有旧集群工具 {name}")
    shutil.rmtree(JOURNAL)
    print("reset 完成，主机已通过空环境检查，原 UID", uid, flush=True)


def check_inventory(ip):
    host.files_to_send()
    k9s_tool.preflight()
    require((host.DEPS / "HOST-OS.txt").read_text().splitlines() == ["ubuntu", "22.04", "x86_64"],
            "目前只支持 Ubuntu 22.04 amd64 专用主机")
    run("bash", host.BASE / "install-host-packages-offline.sh", "--check", host.DEPS)
    run("apt-get", "-o", "Dir::Etc::sourcelist=/dev/null", "-o", "Dir::Etc::sourceparts=-",
        "--no-download", "--no-remove", "--no-install-recommends", "-s", "install",
        *sorted((host.DEPS / "packages").glob("*.deb")), stdout=sp.DEVNULL)
    return inspect_host(ip)


def execute(ip, uid, services, preview, allow_storage=False):
    require(re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", uid), "集群 UID 无效")
    plan = check_inventory(ip)
    plan.update(identity=host.identity(ip), uid=uid, namespaces=reset_network.network_scope(services))
    cmd = reset_command(ip, uid, allow_storage)
    # Stage outside the cluster trees. Never run an unverified container binary.
    with tempfile.TemporaryDirectory(dir="/var/lib", prefix=".sealos-reset-") as tmp:
        reset_network.stage_tools(Path(tmp))
        if preview:
            run(*cmd, "--dry-run")
            print("仅预演，未删除集群。目标 UID", uid)
            return
        require(not JOURNAL.exists() and not JOURNAL.is_symlink(), "存在旧清理记录")
        current = set(AUDIT.glob("*-" + uid))
        print("正在运行原包的目标校验和 Sealos reset", flush=True)
        result = sp.run(cmd, stdout=sp.PIPE, stderr=sp.STDOUT, text=True, errors="replace")
        for line in result.stdout.splitlines():
            if line.startswith(("[PASS]", "[INFO]", "[FAIL]")):
                print(line.replace("[FAIL] reset 后仍有残留：", "[INFO] 需继续清理："), flush=True)
        reset_result(result.returncode, result.stdout)
        new = set(AUDIT.glob("*-" + uid)) - current
        require(len(new) == 1, "无法确定本次 reset 的审计目录")
        plan["audit"] = new.pop().name
        (Path(tmp) / "pending.json").write_text(json.dumps(plan))
        os.rename(tmp, JOURNAL)
    finish(plan)


def pending(ip, expected, preview):
    require(not JOURNAL.is_symlink() and JOURNAL.stat().st_uid == 0 and
            not JOURNAL.stat().st_mode & 0o077, "清理记录目录权限错误")
    plan = json.loads((JOURNAL / "pending.json").read_text())
    require(ip == plan["identity"]["ip"] and expected == plan["uid"],
            "已有未完成的清理，请核实原始 UID 后使用 reset 继续")
    stopped()
    host.files_to_send()
    k9s_tool.preflight()
    if preview:
        print("检测到已卸载的集群，待清理残留", expected)
        return
    finish(plan)
