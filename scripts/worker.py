"""Host-side checks for removing one dedicated Worker, never a control plane."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys

import offline as host
import reset_network as network
from offline import digest, read, require, run

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
TREES = tuple(map(Path, (
    "/etc/cni/net.d", "/opt/cni/bin", "/etc/kubernetes", "/etc/containerd",
    "/opt/containerd", "/run/containerd", "/var/lib/kubelet", "/var/lib/containerd",
    "/var/lib/cni", "/var/lib/sealos/data/default", "/run/cilium",
)))
CONFIG = Path("/root/.kube/config")


def check_paths(before):
    for path in (*TREES, CONFIG, Path("/var/lib/nerdctl")):
        require(path.resolve() == path, f"拒绝操作链接 {path}")
    for path in ("/etc/kubernetes/admin.conf", "/etc/kubernetes/pki/ca.key", "/var/lib/etcd",
                 "/root/.sealos", "/var/lib/nerdctl", "/run/docker.sock", "/run/podman/podman.sock",
                 "/var/lib/containers/storage", "/run/containers/storage", str(host.STATE)):
        require(not os.path.lexists(path), f"疑似控制面或另有数据 {path}")
    for name, allowed in {
        "/etc/kubernetes": {"kubelet.conf", "manifests", "pki", "bootstrap-kubelet.conf"},
        "/etc/kubernetes/manifests": {"kube-sealos-lvscare.yaml"},
        "/etc/kubernetes/pki": {"ca.crt"},
        "/var/lib/sealos": {"data"}, "/var/lib/sealos/data": {"default"},
        "/etc/cni/net.d": {"05-cilium.conflist"}, "/opt/cni/bin": {"cilium-cni", "loopback"},
        "/etc/containerd": {"certs.d", "config.toml"},
        "/etc/containerd/certs.d": {"sealos.hub:5000"},
        "/opt/containerd": {"bin", "lib"},
    }.items():
        path = Path(name)
        require(path.resolve() == path and (not path.exists() or
                {p.name for p in path.iterdir()} <= allowed), f"目录包含其他数据 {name}")
    require(not re.search(r"(?m)^nfs4?$", read("findmnt", "-rn", "-o", "FSTYPE")),
            "主机有 NFS 挂载，拒绝移除")
    for mount in read("findmnt", "-rn", "-o", "TARGET").splitlines():
        if before and (mount.startswith("/run/containerd/io.containerd.") or
                       mount == "/run/cilium/cgroupv2" or
                       re.fullmatch(r"/var/lib/kubelet/pods/[\da-f-]+/volumes/kubernetes.io~"
                                    r"(projected|secret|configmap)/[^/]+", mount)):
            continue
        require(not any(Path(mount) == p or p in Path(mount).parents for p in (*TREES, CONFIG)),
                f"清理目录仍有挂载 {mount}")


def scope(plan):
    path = Path("/etc/kubernetes/manifests/kube-sealos-lvscare.yaml")
    text = path.read_text()
    vip = re.findall(r"- --vs\s+- ([0-9.]+):6443\s", text)
    peers = re.findall(r"- --rs\s+- ([0-9.]+):6443\s", text)
    require(vip == ["10.103.97.2"] and set(peers) == set(plan["masters"]),
            "lvscare VIP 或控制面列表异常")
    api = {"spec": {"clusterIPs": vip, "ports": [{"port": 6443}]}}
    return network.network_scope(plan["services"] + [api])


def inspect(plan, stage):
    check_paths(True)
    require(digest(Path("/etc/kubernetes/pki/ca.crt")) == plan["ca"], "集群 CA 不匹配")
    for binary in ("nft", "ip6tables", "ip6tables-save", "iptables-save", "pgrep", "umount"):
        require(shutil.which(binary), f"缺少清理工具 {binary}")
    require(read("ctr", "ns", "ls", "-q", stderr=sp.DEVNULL) == "k8s.io" and
            'root = "/var/lib/containerd"' in Path("/etc/containerd/config.toml").read_text().splitlines(),
            "非标准 containerd 或另有容器")
    pods = json.loads(read("crictl", "pods", "-o", "json"))["items"]
    require(all(p["metadata"]["namespace"] == "kube-system" and
                p["metadata"]["name"] in plan["pods"] for p in pods if p["state"] == "SANDBOX_READY"),
            "存在未识别运行中的 Pod 沙箱")
    if stage:
        TOOLS.mkdir(mode=0o700)
        network.stage_tools(TOOLS)
    else:
        network.tools_env(TOOLS)
    namespaces = scope(plan)
    (ROOT / "namespaces.json").write_text(json.dumps(namespaces))
    print("Worker 身份、挂载、运行时、网络清理范围已确认", flush=True)


def finish(plan):
    for service in ("containerd", "kubelet", "image-cri-shim"):
        require(sp.run(["systemctl", "is-active", "--quiet", service]).returncode in (3, 4),
                f"{service} 仍在运行")
    for name in ("kubelet", "kube-proxy", "cilium-agent", "containerd", "containerd-shim", "etcd"):
        require(sp.run(["pgrep", "-x", name], stdout=sp.DEVNULL).returncode == 1,
                f"{name} 仍在运行")
    require(not Path("/etc/kubernetes/kubelet.conf").exists(), "Worker 仍有 kubelet 凭据")
    check_paths(True)
    network.cleanup(TOOLS, json.loads((ROOT / "namespaces.json").read_text()), worker=True)
    check_paths(False)
    for path in TREES:
        if path.is_dir():
            shutil.rmtree(path)
    for parent in (Path("/var/lib/sealos/data"), Path("/var/lib/sealos")):
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    host.drop_admin_copy(plan["admin"])
    run("systemctl", "daemon-reload")
    host.clean_host()
    print("Worker 无旧集群、运行时或网络残留，保留系统依赖和 SSH 登录方式", flush=True)


def main():
    host.linux()
    require(re.fullmatch(r"/var/tmp/sealos-join\.[a-zA-Z0-9]{10}", str(ROOT))
            and ROOT.stat().st_uid == 0 and ROOT.stat().st_mode & 0o077 == 0,
            "清理工具暂存目录异常")
    plan = json.load(sys.stdin)
    node = plan["target"]
    who = host.identity(node["ip"])
    require(all(node[k] == v for k, v in who.items()) and who["ip"] not in plan["masters"]
            and node["role"] == "worker", "目标主机身份变化或非 Worker")
    host.drop_admin_copy(plan["admin"], check_only=True)
    if sys.argv[1] == "finish":
        finish(plan)
    else:
        inspect(plan, sys.argv[1] == "stage")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, sp.SubprocessError) as exc:
        sys.exit(f"Worker 检查或清理失败 {exc}")
