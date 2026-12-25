"""Read-only gates and acceptance probes for the two-node round trip."""
import base64
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess as sp
from urllib.parse import quote

import cluster as c
import k9s_tool
import offline as host
import rejoin
from offline import read, require, wait_for

SYSTEM = {"cilium", "cilium-operator", "cilium-envoy", "kube-proxy", "coredns",
          "metrics-server", "csi-nfs-controller", "csi-nfs-node", "ingress-nginx-controller"}
NS = {"default", "kube-system", "kube-node-lease", "kube-public", "ingress-nginx",
      "cilium-secrets"}
PORT_CHECK = """set -eu
test -z "$(ss -Hln '( sport = :2049 )')"
test -z "$(findmnt -rn -t nfs,nfs4 || :)"
"""


def remote(ip, *cmd):
    return read(*c.ssh(ip, list(cmd)), stdin=sp.DEVNULL, timeout=35)


def items(*args):
    return c.get(*args)["items"]


def scope():
    require(not items("pv,pvc,sc", "-A"), "集群存在 PV、PVC 或 StorageClass")
    require({n["metadata"]["name"] for n in items("ns")} <= NS, "发现额外命名空间")
    workloads = items("deploy,ds,sts,jobs,cronjobs,ingress", "-A")
    expected = {("ingress-nginx" if s == "ingress-nginx-controller" else "kube-system", s)
                for s in SYSTEM}
    require(len(workloads) == len(expected) and
            {(w["metadata"]["namespace"], w["metadata"]["name"]) for w in workloads} == expected
            and all(w["kind"] in ("Deployment", "DaemonSet") for w in workloads),
            "仅适用于没有业务负载的配套集群")
    pods = items("pods", "-A")
    for pod in pods:
        meta = pod["metadata"]
        names = SYSTEM | {"kube-apiserver", "kube-controller-manager", "kube-scheduler",
                          "etcd", "kube-sealos-lvscare"}
        require(meta["namespace"] in ("kube-system", "ingress-nginx") and
                any(meta["name"].startswith(n + "-") for n in names)
                and pod["status"]["phase"] == "Running" and not meta.get("deletionTimestamp")
                and any(x["type"] == "Ready" and x["status"] == "True"
                        for x in pod["status"].get("conditions", [])), "存在非系统 Pod 或 Pod 未就绪")
    return pods


def key_state(worker):
    pub = Path(str(host.KEY) + ".pub")
    fingerprint = read("ssh-keygen", "-lf", pub).split()[1]
    # Only a digest of non-deployment authorizations crosses SSH.
    other = remote(worker, "bash", "-ec",
                   "awk '!/sealos-default/' /root/.ssh/authorized_keys | sha256sum")
    return fingerprint, other


def preflight(a):
    uid, nodes = c.guard(a.master_ip)
    require(uid == a.expect_cluster_uid, "集群 UID 不匹配")
    require(set(nodes) == {a.master_ip, a.worker_ip} and
            nodes[a.worker_ip]["role"] == "worker" and nodes[a.master_ip]["role"] == "master"
            and all(n["ready"] for n in nodes.values()), "需要指定的单 Master 和单 Worker 都 Ready")
    require(nodes[a.worker_ip]["uid"] == a.expect_node_uid, "Worker UID 不匹配")
    require(not list(host.KEY.parent.glob("sealos-rejoin-*")) and
            not list(host.STATE.glob("*.pending.json")) and
            not Path("/var/lib/sealos-k8s-reset/pending.json").exists(), "存在未完成的集群操作")
    require(remote(a.worker_ip, "cat", "/etc/machine-id") == nodes[a.worker_ip]["machine"],
            "Worker 身份不符")
    scope()
    return nodes


def removed(a, master_uid):
    uid, nodes = c.guard(a.master_ip)
    require(uid == a.expect_cluster_uid and list(nodes) == [a.master_ip] and
            nodes[a.master_ip]["uid"] == master_uid and nodes[a.master_ip]["ready"],
            "移除后控制面异常")
    scope()
    remote(a.worker_ip, "bash", "-ec", """
test ! -e /etc/kubernetes/kubelet.conf
test ! -e /run/containerd/containerd.sock
if systemctl is-active --quiet kubelet; then exit 1; fi
if systemctl is-active --quiet containerd; then exit 1; fi
""")
    rejoin.precheck(a.master_ip, uid, c.ssh)
    require((rejoin.location(a.worker_ip) / "identity").is_file(), "临时授权不存在")


def rejoined(a, new_uid, old_key, before):
    uid, nodes = c.guard(a.master_ip)
    require(uid == new_uid and set(nodes) == set(before) and
            all(n["ready"] and n["role"] == before[ip]["role"]
                and n["uid"] != before[ip]["uid"] and c.match(before[ip], n)
                for ip, n in nodes.items()), "节点重加后身份或角色异常")
    require(not os.path.lexists(rejoin.location(a.worker_ip)), "临时凭据未回收")
    current, other = key_state(a.worker_ip)
    keys = remote(a.worker_ip, "ssh-keygen", "-lf", "/root/.ssh/authorized_keys")
    require(current != old_key[0] and current in keys and old_key[0] not in keys
            and other == old_key[1], "部署密钥未轮换或其他登录授权发生变化")
    remote(a.worker_ip, "bash", "-ec", """
test ! -e /etc/kubernetes/admin.conf
test ! -e /root/.kube/config
test ! -e /run/systemd/system/kubelet.service.d/91-sealos-bootstrap-dns.conf
if grep -q 'restrict,expiry-time=.* sealos-default$' /root/.ssh/authorized_keys; then exit 1; fi
""")
    return nodes


def registry(ip):
    require(socket.gethostbyname("sealos.hub") == ip, "镜像仓库解析不匹配")
    cfg = Path("/etc/containerd/config.toml").read_text()
    section = next((s for s in re.split(r"(?m)(?=^\s*\[)", cfg)
                    if "sealos.hub:5000" in s and "username" in s and "password" in s), "")
    def field(key):
        if section:
            return re.search(r'(?m)^\s*' + key + r"""\s*=\s*["']([^"']+)["']\s*$""", section)[1]
        return re.search(r'(?m)^\s+registry' + key.capitalize() + r':\s*(\S+)\s*$',
                         c.CLUSTER.read_text())[1].strip("\"'")
    auth = base64.b64encode((field("username") + ":" + field("password")).encode()).decode()

    def request(path, anonymous=False):
        conn = http.client.HTTPConnection(ip, 5000, timeout=8)
        try:
            headers = {"Host": "sealos.hub:5000"}
            if not anonymous:
                headers["Authorization"] = "Basic " + auth
            conn.request("GET", path, headers=headers)
            r = conn.getresponse()
            require(r.status == (401 if anonymous else 200), "仓库鉴权异常")
            return r.read()
        finally:
            conn.close()
    request("/v2/", True)
    request("/v2/")
    repos = json.loads(request("/v2/_catalog"))["repositories"]
    require({"etcd", "kube-apiserver", "kube-proxy", "kube-scheduler",
             "kube-controller-manager", "pause"} <= {r.split("/")[-1] for r in repos},
            "仓库缺少集群镜像")
    for name in repos:
        require(json.loads(request("/v2/" + quote(name, safe="/") + "/tags/list"))["tags"],
                "仓库标签为空")
    return len(repos)


def coverage(pods):
    current = {(p["metadata"]["namespace"], p["metadata"]["name"]) for p in pods}
    data = json.loads(c.kube("get", "--raw=/apis/metrics.k8s.io/v1beta1/pods"))["items"]
    reported = {(p["metadata"]["namespace"], p["metadata"]["name"]) for p in data
                if p["containers"] and all({"cpu", "memory"} <= set(x["usage"]) for x in p["containers"])}
    return len(current) if current and current <= reported else 0


def components(master, worker):
    uid, nodes = c.guard(master)
    require(c.kube("get", "--raw=/livez") == "ok", "API livez 失败")
    c.etcd(master, nodes)
    wait_for("Helm、Pod、CSI 注册、指标", lambda: c.components(nodes), 180)
    for name in ("kube-controller-manager", "kube-scheduler"):
        require(c.get("-n", "kube-system", "lease", name)["spec"]["holderIdentity"], "缺少控制器租约")
    for ip in nodes:
        require(c.tls_ready(ip), "kubelet TLS 未通过")
    require(not [x for x in items("csr") if not x.get("status", {}).get("conditions")], "存在待审 CSR")
    pods = scope()
    counts = wait_for("Pod 资源指标", lambda: coverage(pods), 150)
    agents = [p["metadata"]["name"] for p in pods
              if p["metadata"].get("labels", {}).get("k8s-app") == "cilium"]
    require(len(agents) == len(nodes), "Cilium agent 数量错误")
    for agent in agents:
        def healthy():
            status = c.kube("-n", "kube-system", "exec", agent, "-c", "cilium-agent",
                            "--", "cilium-dbg", "status", "--all-nodes")
            return re.search(r"Hubble:\s+Ok\b", status) and "2/2 reachable" in status
        wait_for("Cilium 和 Hubble", healthy, 180)
    for ip in nodes:
        cmd = """set -eu
systemctl is-active kubelet containerd image-cri-shim
grep -Eq '^(TCP|UDP)' /proc/net/ip_vs
curl -q -fsS --noproxy '*' --max-time 6 http://127.0.0.1:10256/healthz
kubelet --version
containerd --version
crictl version
"""
        result = remote(ip, "bash", "-ec", cmd) if ip == worker else read("bash", "-ec", cmd)
        require("v1.33.6" in result and "1.7.29" in result, "节点组件版本不匹配")
    require(any(p["metadata"]["name"] == "kube-sealos-lvscare-" + nodes[worker]["name"]
                for p in pods), "lvscare 缺失")
    require(remote(worker, "curl", "-q", "-fsS", "--max-time", "8", "--noproxy", "*",
                   "--cacert", c.CA, "https://apiserver.cluster.local:6443/readyz") == "ok",
            "Worker 访问控制面失败")
    require(re.search(r"gitVersion:\s+5\.1\.1\b", read("sealos", "version"))
            and read("helm", "version", "--short").split("+")[0] == "v3.21.0", "工具版本异常")
    require(host.digest(k9s_tool.TARGET) == k9s_tool.BINARY_SHA, "K9s 摘要不匹配")
    return {"控制面": "Kubernetes v1.33.6，etcd、控制器、调度器、kubelet TLS、CSR 正常",
            "节点": "Sealos 5.1.1，containerd 1.7.29，CRI、IPVS、kube-proxy 和 lvscare 正常",
            "Helm v3.21.0": "，".join(f"{k} {v}" for k, v in c.RELEASES.items()),
            "Cilium / Hubble": "两端 2/2 可达", "仓库鉴权及镜像标签": registry(master),
            "Pod CPU 和内存指标": f"{counts}/{len(pods)}"}


def health(master, uid):
    current, nodes = c.guard(master)
    require(current == uid and len(nodes) == 2, "验收期间集群身份变化")
    pods = scope()
    containers = [s for p in pods for s in p["status"]["containerStatuses"]]
    require(all(s["ready"] and s.get("imageID") for s in containers), "存在异常容器")
    for node in items("nodes"):
        conditions = {x["type"]: x["status"] for x in node["status"]["conditions"]}
        require(conditions["Ready"] == "True" and not node["spec"].get("unschedulable")
                and all(conditions[x] == "False" for x in ("DiskPressure", "MemoryPressure", "PIDPressure")),
                "节点不可调度或存在资源压力")
        name = node["metadata"]["name"]
        fs = json.loads(c.kube("get", "--raw=/api/v1/nodes/" + name + "/proxy/stats/summary"))
        require(fs["node"]["runtime"]["imageFs"]["capacityBytes"] > 0, "镜像盘容量未就绪")
    now = dt.datetime.now(dt.timezone.utc)
    warnings = items("events", "-A", "--field-selector", "type=Warning")
    recent = 0
    for event in warnings:
        stamp = event.get("lastTimestamp") or event.get("eventTime") or event["metadata"]["creationTimestamp"]
        recent += (now - dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() < 120
    issues = sum(bool(re.search(r"pull image|imagepull|resolv\.conf|text file busy", e.get("message", ""), re.I))
                 for e in warnings)
    require(not issues, "集群事件中出现拉取镜像、DNS 路径或工具占用错误")
    return {"就绪状态": f"{len(nodes)} 节点，{len(pods)} Pod，{len(containers)} 容器",
            "最近 120 秒 Warning 事件": recent, "拉取镜像、DNS 路径及工具占用告警": issues,
            "容器累计重启计数": ", ".join(f"{s['name']}={s['restartCount']}" for s in containers
                                     if s["restartCount"]) or "0"}
