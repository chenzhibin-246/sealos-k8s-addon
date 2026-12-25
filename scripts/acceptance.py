"""Read-only checks for two-node installation and replacement workflows."""
import base64
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess as sp
import time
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


def node_versions(result, info, target):
    runtime = re.search(r"(?m)^containerd \S+ v?([0-9]+\.[0-9]+\.[0-9]+)(?: |$)", result)
    require("Kubernetes " + target in result.splitlines() and info["kubeletVersion"] == target,
            f"kubelet 与目标 {target} 不符，请核对集群镜像及节点版本")
    require(runtime and info["containerRuntimeVersion"] == "containerd://" + runtime[1]
            and re.search(r"(?m)^RuntimeName:[ \t]+containerd[ \t]*$", result)
            and re.search(r"(?m)^RuntimeVersion:[ \t]+v?" + re.escape(runtime[1]) + r"[ \t]*$", result)
            and re.search(r"(?m)^RuntimeApiVersion:[ \t]+v1[ \t]*$", result),
            "containerd、CRI v1 与节点上报版本不一致，请核对运行时和 CRI 端点")
    return runtime[1]


def components(master, worker, base=None):
    uid, nodes = c.guard(master, base)
    target = c.kubernetes_image(base).rsplit(":", 1)[1]
    require(json.loads(c.kube("get", "--raw=/version"))["gitVersion"] == target,
            f"API Server 与目标 {target} 不符，请核对集群镜像")
    node_info = {item["metadata"]["name"]: item["status"]["nodeInfo"] for item in items("nodes")}
    runtimes = set()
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
echo
kubelet --version
containerd --version
crictl version
"""
        result = remote(ip, "bash", "-ec", cmd) if ip == worker else read("bash", "-ec", cmd)
        runtimes.add(node_versions(result, node_info[nodes[ip]["name"]], target))
    require(len(runtimes) == 1, "两机运行时版本不同，请核对集群镜像和系统服务")
    runtime = runtimes.pop()
    if c.kubernetes_image(base) == c.K8S_IMAGE:
        require(runtime == "1.7.29", "原始完整包的 containerd 版本不匹配")
    require(any(p["metadata"]["name"] == "kube-sealos-lvscare-" + nodes[worker]["name"]
                for p in pods), "lvscare 缺失")
    require(remote(worker, "curl", "-q", "-fsS", "--max-time", "8", "--noproxy", "*",
                   "--cacert", c.CA, "https://apiserver.cluster.local:6443/readyz") == "ok",
            "Worker 访问控制面失败")
    sealos = host.check_sealos_cli(read("sealos", "version"), base)
    require(read("helm", "version", "--short").split("+")[0] == "v3.21.0", "Helm 版本异常")
    require(host.digest(k9s_tool.TARGET) == k9s_tool.BINARY_SHA, "K9s 摘要不匹配")
    return {"控制面": f"Kubernetes {target}，etcd、控制器、调度器、kubelet TLS、CSR 正常",
            "节点": f"Sealos {sealos}，containerd {runtime}，CRI、IPVS、kube-proxy 和 lvscare 正常",
            "Helm v3.21.0": "，".join(f"{k} {v}" for k, v in c.RELEASES.items()),
            "Cilium / Hubble": "两端 2/2 可达", "仓库鉴权及镜像标签": registry(master),
            "Pod CPU 和内存指标": f"{counts}/{len(pods)}"}


def runtime_images(master, worker, base=None):
    """Check running image IDs against the right node's local CRI and containerd inventory."""
    _, nodes = c.guard(master, base)
    pods = scope()
    counts = {}
    for ip in (master, worker):
        def local(*argv):
            return read(*argv, timeout=35) if ip == master else remote(ip, *argv)

        table = local("ctr", "-n", "k8s.io", "images", "list")
        registered = {cols[2] for row in table.splitlines() if len(cols := row.split()) >= 3
                      and re.fullmatch("sha256:[0-9a-f]{64}", cols[2])}
        require(registered, f"{ip} 缺少 containerd k8s.io 镜像清单")
        for image in json.loads(local("crictl", "images", "-o", "json"))["images"]:
            registered.add(image["id"])
            registered.update(s.split("@")[-1] for s in image.get("repoDigests") or [])
        count = 0
        for pod in pods:
            if pod["spec"]["nodeName"] != nodes[ip]["name"]:
                continue
            for status in pod["status"]["containerStatuses"]:
                image_id = status["imageID"].split("@")[-1].split("://")[-1]
                require(status["ready"] and status["state"].get("running") is not None
                        and image_id and image_id in registered, f"{ip} 运行镜像未匹配 {status['name']}")
                print("运行镜像", ip, status["image"], image_id, flush=True)
                count += 1
        require(count, f"{ip} 未发现运行中的系统容器")
        counts[ip] = count
    return {"运行容器镜像": "，".join(f"{k} 已核对 {v} 个容器" for k, v in counts.items())}


def ingress_readiness():
    """Repeat the controller's actual HTTP readiness probe and detect new Warning events."""
    ns = "ingress-nginx"
    pods = [p for p in items("pods", "-n", ns)
            if p["metadata"]["name"].startswith("ingress-nginx-controller-")]
    require(len(pods) == 1, "预期一个 Ingress Controller")
    pod = pods[0]
    name, uid = pod["metadata"]["name"], pod["metadata"]["uid"]
    ip = pod["status"]["podIP"]
    probe = pod["spec"]["containers"][0]["readinessProbe"]
    http = probe["httpGet"]
    require(http["path"] == "/healthz" and http["port"] == 10254 and http.get("scheme", "HTTP") == "HTTP"
            and ip in c.inventory(), "Ingress 健康检查地址不匹配")

    def warnings():
        return sum(e.get("count") or 1 for e in items("events", "-n", ns, "--field-selector", "type=Warning")
                   if e["involvedObject"].get("uid") == uid)

    before = warnings()
    elapsed = []
    for i in range(13):
        if i:
            time.sleep(10)
        code, seconds = read("curl", "-q", "-sS", "--noproxy", "*", "--max-time",
                             str(probe.get("timeoutSeconds", 1)), "-o", "/dev/null",
                             "-w", "%{http_code} %{time_total}", f"http://{ip}:10254/healthz").split()
        current = c.get("-n", ns, "pod", name)
        require(code == "200" and current["metadata"]["uid"] == uid
                and all(s["ready"] for s in current["status"]["containerStatuses"]),
                "Ingress 探针异常或控制器已变化")
        elapsed.append(float(seconds) * 1000)
        print("Ingress healthz", i + 1, code, "ms", round(elapsed[-1], 3), flush=True)
    require(warnings() == before, "Ingress 就绪探针复查出现新告警，请检查 Controller 事件")
    return {"Ingress 连续复查": f"13/13 通过，最长 {max(elapsed):.3f} ms，期间没有新增告警"}


def health(master, uid, base=None):
    current, nodes = c.guard(master, base)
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
