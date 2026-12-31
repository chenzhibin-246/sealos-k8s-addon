#!/usr/bin/env python3
"""在第一台控制面上离线安装、验收、增加 Master 或 Worker。"""
import argparse
import base64
import concurrent.futures as futures
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess as sp
import sys
import tarfile
import tempfile
import time

import access
import host_probe
import rejoin
import profiles
import k9s_tool
import nfs_server
import reset
import offline as host
import official
from offline import (KIT, BASE, BUNDLE, CHECK, KEY, STATE, identity, ipv4,
                     read, require, run, wait_for)

CLUSTER = Path("/root/.sealos/default/Clusterfile")
CONFIG = "/etc/kubernetes/admin.conf"
CA = "/etc/kubernetes/pki/ca.crt"
PENDING = STATE / "add.pending.json"
K8S_IMAGE = "swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/labring/kubernetes:v1.33.6"
CONTROLLER = ("swr.cn-north-4.myhuaweicloud.com/ddn-k8s/registry.k8s.io/"
              "ingress-nginx/controller:v1.15.1")
RELEASES = {"cilium": "1.19.4", "csi-driver-nfs": "4.13.6",
            "ingress-nginx": "4.15.1", "metrics-server": "3.13.1"}


API_RETRIES = 0
TRANSIENT_GET = re.compile(
    r"client\.timeout exceeded|context deadline exceeded|i/o timeout|"
    r"tls handshake timeout|connection reset by peer|timeout awaiting response headers",
    re.I)


def kube(*args, **kwargs):
    """Retry transport failures only for read-only gets, never replay a mutation."""
    global API_RETRIES
    cmd = ("kubectl", "--kubeconfig", CONFIG, "--request-timeout=20s", *args)
    if args[:1] != ("get",) or kwargs:
        return read(*cmd, **kwargs)
    # Record a bounded operation label rather than stderr, request credentials or payload.
    label = " ".join(str(arg) for arg in args[:4]).split("?", 1)[0][:128]
    for attempt in range(4):
        try:
            return read(*cmd, stderr=sp.PIPE, timeout=30)
        except (sp.CalledProcessError, sp.TimeoutExpired) as exc:
            transient = isinstance(exc, sp.TimeoutExpired) or TRANSIENT_GET.search(str(exc.stderr))
            if not transient or attempt == 3:
                exc.api_operation = label
                exc.api_attempts = attempt + 1
                print(f"kubectl {label} 失败，尝试 {attempt + 1} 次", file=sys.stderr, flush=True)
                raise
            API_RETRIES += 1
            delay = 2 ** attempt
            print(f"只读 API 查询暂时失败，{delay} 秒后重试 {attempt + 1}/3，kubectl {label}",
                  file=sys.stderr, flush=True)
            time.sleep(delay)


def get(*args):
    return json.loads(kube("get", *args, "-o", "json"))


def ssh(ip, command):
    return ["ssh", "-T", "-i", str(KEY), "-p", "22", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
            "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            "root@" + ipv4(ip), shlex.join([str(x) for x in command])]


def append_line(path, line):
    require(not path.is_symlink(), f"拒绝修改链接 {path}")
    existing = path.read_text() if path.exists() else ""
    if line not in existing.splitlines():
        with path.open("a") as dst:
            if existing and not existing.endswith("\n"):
                dst.write("\n")
            dst.write(line + "\n")
    path.chmod(0o600)


def self_ssh(ip):
    ipv4(ip)
    KEY.parent.mkdir(mode=0o700, exist_ok=True)
    require(not KEY.parent.is_symlink() and not KEY.is_symlink(), "SSH 目录或密钥不应为链接")
    pub = Path(str(KEY) + ".pub")
    if not KEY.exists():
        require(not pub.exists(), f"已有孤立公钥 {pub}")
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", KEY, "-C", "sealos-default")
    require(KEY.stat().st_uid == 0 and KEY.stat().st_mode & 0o077 == 0, "部署密钥权限异常")
    derived = read("ssh-keygen", "-y", "-P", "", "-f", KEY).split()[:2]
    require(derived == pub.read_text().split()[:2] and derived[0] == "ssh-ed25519",
            "专用密钥对不匹配")
    append_line(KEY.parent / "authorized_keys",
                f'from="{ip}",no-agent-forwarding,no-X11-forwarding ' + pub.read_text().strip())
    trust = KEY.parent / "known_hosts"
    host_key = Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()[:2]
    require(host_key[0] == "ssh-ed25519", "缺少本机 Ed25519 主机公钥")
    if trust.exists():
        found = sp.run(["ssh-keygen", "-F", ip, "-f", trust], capture_output=True, text=True)
        if found.returncode == 0:
            require(any(x.split()[1:3] == host_key for x in found.stdout.splitlines()),
                    "已记录的 SSH 主机身份不匹配，请核实")
        else:
            require(found.returncode == 1 and not found.stderr, "读取 known_hosts 失败")
            append_line(trust, ip + " " + " ".join(host_key))
    else:
        append_line(trust, ip + " " + " ".join(host_key))
    require(read(*ssh(ip, ["id", "-u"]), stdin=sp.DEVNULL) == "0", "本机 SSH 验证失败")


def install_helm():
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "helm"
        with tarfile.open(BUNDLE / "bin/helm-v3.21.0-linux-amd64.tar.gz") as tar:
            with tar.extractfile("linux-amd64/helm") as src, binary.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        existing = shutil.which("helm")
        if existing:
            require(host.digest(binary) == host.digest(Path(existing)), "已有不同版本的 Helm")
        else:
            run("install", "-m", "0755", binary, "/usr/local/bin/helm")
    require(read("helm", "version", "--short").split("+")[0] == "v3.21.0", "Helm 版本异常")


def inventory():
    result = {}
    for item in get("nodes")["items"]:
        meta, status = item["metadata"], item["status"]
        ips = [a["address"] for a in status["addresses"] if a["type"] == "InternalIP"]
        require(len(ips) == 1 and ips[0] not in result, "只支持唯一 IPv4 InternalIP 的节点")
        result[ips[0]] = {
            "ip": ips[0], "uid": meta["uid"], "name": meta["name"], "machine": status["nodeInfo"]["machineID"],
            "role": "master" if "node-role.kubernetes.io/control-plane" in meta["labels"] else "worker",
            "ready": any(c["type"] == "Ready" and c["status"] == "True"
                         for c in status["conditions"]),
        }
    return result


def match(who, node):
    return node and all(who[k] == node[k] for k in ("ip", "name", "machine"))


def kubernetes_image(base=None):
    target = official.selected(base or BASE)
    return target["ref"] if target else K8S_IMAGE


def cluster_hosts(text, base=None):
    # The supported Clusterfile format stores a sequence of IPs and roles.
    require("\n  phase: ClusterSuccess" in text and "\n  hosts:\n" in text
            and re.search(r"(?m)^[ \t]*- [\"']?" + re.escape(kubernetes_image(base)) + r"[\"']?[ \t]*$", text),
            "Clusterfile 状态或集群镜像不匹配")
    hosts = {}
    for block in text.split("\n  hosts:\n", 1)[1].split("  - ips:\n")[1:]:
        group = re.match(r"((?:    - [0-9.]+:22\n)+)    roles:\n((?:    - [\w-]+\n)+)", block)
        require(group, "不支持的 Sealos 主机记录")
        roles = re.findall(r"    - ([\w-]+)\n", group[2])
        require(("master" in roles) != ("node" in roles), f"无效节点角色 {roles}")
        for ip in re.findall(r"    - ([0-9.]+):22\n", group[1]):
            require(ip not in hosts, "Clusterfile 节点重复")
            hosts[ip] = "master" if "master" in roles else "worker"
    require(hosts and next(iter(hosts.values())) == "master", "无法定位首个控制面")
    return hosts


def guard(ip, base=None):
    uid = (STATE / "cluster.uid").read_text().strip()
    require(uid and uid == get("namespace", "kube-system")["metadata"]["uid"],
            "kube-system UID 与安装记录不匹配")
    wait_for("API /readyz", lambda: kube("get", "--raw=/readyz") == "ok", 45)
    declared = cluster_hosts(CLUSTER.read_text(), base)
    nodes = inventory()
    require(next(iter(declared)) == ip and match(identity(ip), nodes.get(ip)),
            "请在原始控制面使用其本机私网地址执行")
    require(declared == {addr: n["role"] for addr, n in nodes.items()},
            "Sealos 和 Kubernetes 节点清单或角色不一致，请检查部分完成的扩容")
    return uid, nodes


def ensure_bootstrap():
    cm = get("-n", "kube-system", "cm", "kubelet-config")
    old = cm["data"]["kubelet"]
    new = host.bootstrap_yaml(old)
    if old != new:
        patch = {"metadata": {"resourceVersion": cm["metadata"]["resourceVersion"]},
                 "data": {"kubelet": new}}
        kube("-n", "kube-system", "patch", "cm", "kubelet-config",
             "--type=merge", "-p", json.dumps(patch))
    host.local_tls()


def validate_csr(csr, node):
    spec = csr["spec"]
    user = "system:node:" + node["name"]
    require(not csr.get("status", {}).get("conditions") and
            not csr.get("status", {}).get("certificate") and
            spec["signerName"] == "kubernetes.io/kubelet-serving" and
            spec["username"] == user and sorted(spec["groups"]) ==
            ["system:authenticated", "system:nodes"] and
            sorted(spec["usages"]) in (["digital signature", "server auth"],
                                       ["digital signature", "key encipherment", "server auth"]),
            "拒绝非预期签名者、申请人、组、用途或已处理的 CSR")
    pem = base64.b64decode(spec["request"], validate=True)
    result = sp.run(["openssl", "req", "-noout", "-verify", "-subject",
                     "-nameopt", "RFC2253", "-text"], input=pem, capture_output=True, check=True)
    text = result.stdout.decode()
    require(b"verify OK" in result.stderr and
            f"subject=CN={user},O=system:nodes" in text.splitlines(), "CSR 签名或主题不匹配")
    extensions = text.split("Requested Extensions:")[-1].split("Signature Algorithm:")[0].strip()
    san = re.fullmatch(r"X509v3 Subject Alternative Name:\s*\n\s*([^\n]+)", extensions)
    require(san and sorted(san[1].strip().split(", ")) ==
            ["DNS:" + node["name"], "IP Address:" + node["ip"]], "拒绝缺失或多余的 SAN")


def tls_ready(ip):
    context = ssl.create_default_context(cafile=CA)
    try:
        with socket.create_connection((ip, 10250), timeout=5) as sock:
            with context.wrap_socket(sock, server_hostname=ip):
                return True
    except OSError:
        return False


def serving(node):
    # Approve exactly the object we checked. The API enforces UID/resourceVersion.
    def probe():
        if tls_ready(node["ip"]):
            return True
        live = inventory().get(node["ip"])
        require(match(node, live), "证书申请期间节点身份变化")
        candidates = [x for x in get("csr")["items"]
                      if x["spec"]["signerName"] == "kubernetes.io/kubelet-serving"
                      and x["spec"]["username"] == "system:node:" + node["name"]
                      and not x.get("status", {}).get("conditions")]
        require(len(candidates) <= 1, "同一节点出现多个待批准 CSR，请人工核对")
        if candidates and not approved:
            meta = candidates[0]["metadata"]
            name = meta["name"]
            csr = get("csr", name)
            require(csr["metadata"]["uid"] == meta["uid"], "CSR 身份发生变化")
            validate_csr(csr, node)
            csr["status"] = {"conditions": [{
                "type": "Approved", "status": "True", "reason": "VerifiedKubelet",
                "message": "Checked node identity, CSR signature, usages, subject and SAN",
                "lastUpdateTime": datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")}]}
            path = "/apis/certificates.k8s.io/v1/certificatesigningrequests/"
            kube("replace", "--raw", path + name + "/approval", "-f", "-", input=json.dumps(csr))
            approved.append(name)
            print("已批准", name, node["name"], node["ip"])
        return False
    approved = []
    wait_for("kubelet 服务端证书 " + node["ip"], probe, 240)


def etcd(master, nodes):
    masters = {x["name"] for x in nodes.values() if x["role"] == "master"}
    cmd = ["-n", "kube-system", "exec", "etcd-" + nodes[master]["name"], "--", "etcdctl",
           "--cacert=/etc/kubernetes/pki/etcd/ca.crt",
           "--cert=/etc/kubernetes/pki/etcd/healthcheck-client.crt",
           "--key=/etc/kubernetes/pki/etcd/healthcheck-client.key"]
    members = json.loads(kube(*cmd, "member", "list", "-w", "json"))["members"]
    require(len(members) == len(masters) and {x.get("name") for x in members} == masters
            and not any(x.get("isLearner") for x in members), "etcd 成员与 Master 清单不一致")
    health = json.loads(kube(*cmd, "endpoint", "health", "--cluster", "-w", "json"))
    require(len(health) == len(masters) and all(x["health"] for x in health),
            "etcd 端点未全部健康")
    print(f"etcd 已核对 {len(masters)} 个投票成员及端点")


def components(nodes):
    releases = json.loads(read("helm", "list", "-A", "-o", "json", "--kubeconfig", CONFIG))
    for name, version in RELEASES.items():
        ns = "ingress-nginx" if name == "ingress-nginx" else "kube-system"
        require(any(x["name"] == name and x["namespace"] == ns and x["status"] == "deployed"
                    and x["chart"] == f"{name}-{version}" for x in releases),
                f"Helm 版本或状态异常 {ns}/{name}")
    metrics = get("-n", "kube-system", "deployment", "metrics-server")
    require(not any(a.startswith("--kubelet-insecure-tls")
                    for c in metrics["spec"]["template"]["spec"]["containers"]
                    for a in c.get("args", [])), "Metrics Server 跳过了证书校验")
    get("csidriver", "nfs.csi.k8s.io")
    registered = {x["metadata"]["name"] for x in get("csinodes")["items"]
                  if any(d["name"] == "nfs.csi.k8s.io" for d in x["spec"].get("drivers") or [])}
    if not all(n["name"] in registered for n in nodes.values()):
        return False
    ds = get("-n", "kube-system", "ds")["items"]
    for name in ("cilium", "cilium-envoy", "kube-proxy", "csi-nfs-node"):
        if not any(d["metadata"]["name"] == name and
                   d["status"].get("numberReady", 0) == len(nodes) ==
                   d["status"]["desiredNumberScheduled"] for d in ds):
            return False
    for ns, name in (("kube-system", "coredns"), ("kube-system", "cilium-operator"),
                     ("kube-system", "metrics-server"), ("kube-system", "csi-nfs-controller"),
                     ("ingress-nginx", "ingress-nginx-controller")):
        d = get("-n", ns, "deployment", name)
        if d["status"].get("availableReplicas", 0) != d["spec"]["replicas"] or not d["spec"]["replicas"]:
            return False
    for n in nodes.values():
        if n["role"] == "master":
            for name in ("kube-apiserver", "kube-controller-manager", "kube-scheduler", "etcd"):
                pod = get("-n", "kube-system", "pod", name + "-" + n["name"])
                if not any(c["type"] == "Ready" and c["status"] == "True"
                           for c in pod["status"].get("conditions", [])):
                    return False
    top = kube("top", "nodes", "--no-headers")
    measured = {line.split()[0] for line in top.splitlines() if "<unknown>" not in line}
    if measured != {n["name"] for n in nodes.values()}:
        return False
    print(top)
    return True


def smoke(master, nodes, client_ip, server_ip=None):
    server_ip = server_ip or master
    ns = "sealos-test-" + secrets.token_hex(6)
    token = ns + "-ok"
    domain = ns + ".invalid"
    nginx = ("pid /tmp/verify.pid; error_log stderr; events {} http { access_log off; "
             "client_body_temp_path /tmp/body; proxy_temp_path /tmp/proxy; "
             "fastcgi_temp_path /tmp/fast; server { listen 18080; location / { "
             'return 200 "' + token + '"; } } }')

    def pod(name, address, command):
        return {"apiVersion": "v1", "kind": "Pod",
                "metadata": {"name": name, "labels": {"app": name}},
                "spec": {"nodeSelector": {"kubernetes.io/hostname": nodes[address]["name"]},
                         "tolerations": [{"key": "node-role.kubernetes.io/control-plane",
                                          "operator": "Exists", "effect": "NoSchedule"}],
                         "restartPolicy": "Never",
                         "automountServiceAccountToken": False, "terminationGracePeriodSeconds": 1,
                         "containers": [{"name": name, "image": CONTROLLER,
                                         "imagePullPolicy": "Never",
                                         "command": ["/bin/sh", "-ec", command]}]}}

    docs = [
        pod("echo", server_ip, "echo " + shlex.quote(nginx) +
            " > /tmp/verify.conf; exec nginx -c /tmp/verify.conf -g 'daemon off;'"),
        pod("client", client_ip, "sleep 480"),
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "echo"},
         "spec": {"selector": {"app": "echo"}, "ports": [{"port": 80, "targetPort": 18080}]}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
         "metadata": {"name": "echo", "annotations": {"nginx.ingress.kubernetes.io/ssl-redirect": "false"}},
         "spec": {"ingressClassName": "nginx", "tls": [{"hosts": [domain], "secretName": "probe-tls"}],
                  "rules": [
             {"host": domain, "http": {"paths": [{"path": "/", "pathType": "Prefix",
              "backend": {"service": {"name": "echo", "port": {"number": 80}}}}]}}]}},
    ]
    print("网络验收", client_ip, "→", server_ip, ns, flush=True)
    tls = tempfile.TemporaryDirectory()
    cert, key = Path(tls.name) / "client.crt", Path(tls.name) / "tls.key"
    kube("create", "namespace", ns)
    try:
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=" + domain, "-addext", "subjectAltName=DNS:" + domain,
            "-out", cert, "-keyout", key, stderr=sp.DEVNULL)
        kube("-n", ns, "create", "secret", "tls", "probe-tls", "--cert", cert, "--key", key)
        kube("-n", ns, "create", "-f", "-", input=json.dumps(
            {"apiVersion": "v1", "kind": "List", "items": docs}))
        run("kubectl", "-n", ns, "wait", "pod", "--all", "--for=condition=Ready", "--timeout=90s")
        for name, addr in (("echo", server_ip), ("client", client_ip)):
            obj = get("-n", ns, "pod", name)
            require(obj["spec"]["nodeName"] == nodes[addr]["name"], f"{name} 调度结果不匹配")
            print("调度通过", name, obj["spec"]["nodeName"], obj["status"]["podIP"])
        target = get("-n", ns, "pod", "echo")["status"]["podIP"]
        kube("-n", ns, "exec", "client", "--", "nslookup", "kubernetes.default.svc.cluster.local")
        curl = ["curl", "--noproxy", "*", "-fsS", "--max-time", "5", "-w", " HTTP=%{http_code}"]
        expected = token + " HTTP=200"
        for url in (f"http://{target}:18080", f"http://echo.{ns}.svc.cluster.local"):
            wait_for(url, lambda: kube("-n", ns, "exec", "client", "--", *curl, url) == expected, 45)
            print("HTTP 200", url)
        # hostNetwork follows the controller when Kubernetes reschedules it.
        pods = get("-n", "ingress-nginx", "pod", "-l", "app.kubernetes.io/component=controller")
        ingress = next(p["status"]["hostIP"] for p in pods["items"]
                       if not p["metadata"].get("deletionTimestamp") and
                       p["status"]["phase"] == "Running")
        require(ingress in nodes, "Ingress 所在节点不在本集群")
        edge = server_ip if client_ip == master else client_ip
        for dst, port in ((ingress, 80), (edge, 30080), (ingress, 443), (edge, 30443)):
            scheme = "https" if port in (443, 30443) else "http"
            url = f"{scheme}://{domain}:{port}/"
            cmd = [*curl, "--resolve", f"{domain}:{port}:{dst}", "--cacert", cert, url]
            wait_for(url, lambda: read(*cmd, stderr=sp.DEVNULL) == expected, 60)
            print(scheme.upper(), "200", dst, port, "已核对响应与域名")
    finally:
        tls.cleanup()
        run("kubectl", "delete", "namespace", ns, "--timeout=120s")


def verify(ip, tests=()):
    uid, nodes = guard(ip)
    print("kube-system UID", uid)
    print(kube("get", "nodes", "-o", "wide"))
    require(all(x["ready"] for x in nodes.values()), "有节点未就绪")
    for address in nodes:
        require(tls_ready(address), f"kubelet CA 或 IP 校验失败 {address}")
    etcd(ip, nodes)
    wait_for("系统组件、DaemonSet 和 Metrics API", lambda: components(nodes), 300)
    host.check_images()
    nfs_server.verify_managed()
    if k9s_tool.TARGET.is_file() and not k9s_tool.TARGET.is_symlink() and \
            host.digest(k9s_tool.TARGET) == k9s_tool.BINARY_SHA:
        k9s_tool.verify_binary(k9s_tool.TARGET)
        print("K9s 已核验", k9s_tool.VERSION)
    else:
        print("本机尚未安装本包的 K9s，可使用 install-k9s 单独安装")
    for client in tests:
        smoke(ip, nodes, client)
        if client != ip:
            smoke(ip, nodes, ip, client)
    print("验收通过", len(nodes), "个节点", flush=True)


def check_host(ip, role, *, live=False, remote_host=False, stage_bytes=0, log=None, transport=None, strict=False):
    """Probe deployment prerequisites without requiring a running node to be empty."""
    label = ("Worker" if role == "worker" else "Master") + " " + ipv4(ip)

    def emit(line):
        print(line, flush=True)
        if log is not None:
            print(line, file=log, flush=True)

    emit(f"\n=== {label} 主机部署条件检查（只读） ===")
    try:
        if remote_host:
            cmd = (transport or ssh)(ip, ["python3", "-I", "-B", "-", ip])
            facts = json.loads(read(*cmd, input=host.resource("host_probe.py"), timeout=60))
        else:
            facts = host_probe.collect(ip)
        rows = host_probe.evaluate(facts, role, live, stage_bytes, strict)
    except (OSError, ValueError, KeyError, TypeError, sp.SubprocessError) as exc:
        emit(f"[FAIL] {label} 采集失败 {type(exc).__name__}")
        raise RuntimeError(f"{label} 无法完整检查，请核对 SSH、Python 和系统工具") from exc
    for status, item, value in rows:
        emit(f"[{status}] {item}  {value}")
        if status in ("FAIL", "WARN"):
            emit(f"  处理建议  {host_probe.remedy(item, role)}")
    failed = [item for status, item, _ in rows if status == "FAIL"]
    require(not failed, f"{label} 不满足部署条件，停止操作。未通过项 " + "、".join(failed))
    warnings = [item for status, item, _ in rows if status == "WARN"]
    summary = (f"{facts['os']} {facts['version']} {facts['arch']}，CPU {facts['cpu']}，"
               f"内存 {facts['ram']/host_probe.GIB:.2f} GiB，/var/lib 可用 "
               f"{facts['disk']/host_probe.GIB:.1f} GiB，内核 {facts['release']}，"
               f"swap 关闭，提醒 {', '.join(warnings) or '无'}")
    emit(f"[PASS] {label} 基础条件通过。{summary}")
    return summary


def check_environment(master, worker=None):
    if os.path.lexists(STATE / "cluster.uid"):
        uid, nodes = guard(master)
        if worker:
            require(worker in nodes and nodes[worker]["role"] == "worker",
                    "指定地址不是当前集群的 Worker，扩容预检请使用 add-worker --plan")
        check_host(master, "reinstall" if worker else "master", live=True)
        print("当前 kube-system UID", uid)
        if worker:
            check_host(worker, "worker", live=True, remote_host=True)
            print("当前 Worker UID", nodes[worker]["uid"])
        print("已完成现有节点只读检查。日常验收使用 verify，双节点测试重建使用 roundtrip。")
        return
    require(not worker, "双节点检查仅适用于已有集群。新主机只需指定 --master-ip")
    if not any(os.path.lexists(p) for p in (BASE, host.DEPS, KIT / "tools")):
        check_host(master, "master")
        host.clean_host()
        print("空机基础检查通过。尚未验证依赖和镜像，请使用 check --offline-dir 或在旧完整包目录预检。")
        return
    install(master, check=True)


def install(ip, resume=False, check=False):
    marker = STATE / "bootstrap.pending.json"
    if not resume:
        check_host(ip, "master")
        host.clean_host()
    host.files_to_send()
    k9s_tool.preflight()
    if not resume:
        try:
            host.preflight(ip)
        except host.MissingRockyKey:
            # Only the signed, pinned Rocky profile in a staged split kit is
            # eligible. Never promote a key for an arbitrary legacy directory.
            import linux_packages
            import rocky
            rpm, _ = linux_packages.PROFILES["rpm"]
            if not (host.ENTRY and official.selected(BASE) and
                    host.digest(host.DEPS / "SHA256SUMS") == official.addons()[rpm + "/SHA256SUMS"]):
                raise
            rocky.repair_key(check_only=check)
            if not check:
                host.rpm_packages(test=True)
        if check:
            print("预检完成，未安装或修改主机")
            return
        before = reset.baseline(ip)
        host.prepare(ip)
        self_ssh(ip)
        STATE.mkdir(mode=0o700, exist_ok=True)
        if before is not None:
            with (STATE / reset.ORIGIN.name).open("x") as f:
                json.dump(before, f)
        with marker.open("x") as f:
            json.dump(identity(ip), f)
    else:
        require(not PENDING.exists() and marker.is_file() and
                json.loads(marker.read_text()) == identity(ip), "未找到匹配的首节点安装任务")
    if not (STATE / "cluster.uid").exists():
        try:
            with host.reserve_bootstrap_ports():
                selected = official.selected(BASE)
                run("bash", CHECK, "install-k8s", "--bundle-dir", BUNDLE, "--master-ip", ip,
                    "--ssh-key", KEY, "--ssh-user", "root", "--ssh-port", "22", "--ssh-auth", "key",
                    *(["--kubernetes-image", selected["ref"]] if selected else []),
                    sealos_log=True)
        finally:
            if CLUSTER.is_file() and not CLUSTER.is_symlink():
                CLUSTER.chmod(0o600)
    wait_for("首节点注册", lambda: match(identity(ip), inventory().get(ip)), 120)
    _, nodes = guard(ip)
    require(len(nodes) == 1, "只允许在首节点续装插件")
    CLUSTER.chmod(0o600)
    install_helm()
    k9s_tool.install()
    ensure_bootstrap()
    serving(nodes[ip])
    host.import_cilium()
    run("bash", CHECK, "install-addons", "--bundle-dir", BUNDLE, "--kubeconfig", CONFIG)
    verify(ip, [ip])
    marker.unlink()


def validate_targets(nodes, targets, role):
    require(role in ("worker", "master") and targets, "请指定新节点角色和地址")
    existing = {field: {n[field] for n in nodes.values()} for field in ("ip", "name", "machine")}
    for node in targets:
        for field, seen in existing.items():
            value = node[field]
            require(value and value not in seen, f"新节点 {field} 为空或重复 {value}")
            seen.add(value)
    masters = sum(n["role"] == "master" for n in nodes.values())
    if role == "master" and (masters + len(targets)) % 2 == 0:
        print("警告：扩容后 etcd 为偶数成员，建议安排奇数个控制面。", file=sys.stderr)


def add_command(role, addresses):
    option = {"master": "--masters", "worker": "--nodes"}[role]
    return ["sealos", "add", "--cluster", "default", option, ",".join(map(ipv4, addresses)),
            "--user", "root", "--port", "22", "--pk", str(KEY)]


def remote(node, master, action):
    cmd = ["python3", "-B", *host.staged_program(node["stage"]), action, node["ip"], master]
    if action != "check":
        cmd.append(node["machine"])
    if action == "tls" and node.get("worker_admin_sha"):
        cmd.extend(["--worker-admin-sha", node["worker_admin_sha"]])
    if action == "check":
        try:
            result = read(*ssh(node["ip"], cmd), timeout=300)
        except sp.CalledProcessError as exc:
            print(exc.stdout, file=sys.stderr)
            raise
        report, _, last = result.rpartition("\n")
        print(report)
        data = json.loads(last)
        require(data["ip"] == node["ip"], "SSH 目标地址不匹配")
        node.update(name=data["name"], machine=data["machine"])
    else:
        run(*ssh(node["ip"], cmd), timeout=2100 if action == "images" else 600)


def stage(master, node, names):
    ip = node["ip"]
    fingerprint = read(*ssh(ip, ["sh", "-ec",
        '. /etc/os-release; printf "%s\\n" "$ID" "$VERSION_ID" "$(uname -m)"']), timeout=30)
    root, packages = profiles.select(KIT, fingerprint)
    sources = [name for name in names if not name.startswith("host-packages/")]
    size = sum((KIT / name).stat().st_size for name in sources)
    size += sum((root / name).stat().st_size for name in packages)
    check_host(ip, node["role"], remote_host=True, stage_bytes=size)
    folder = read(*ssh(ip, ["mktemp", "-d", "/var/tmp/sealos-join.XXXXXXXXXX"]))
    require(re.fullmatch(r"/var/tmp/sealos-join\.[a-zA-Z0-9]{10}", folder),
            "远端临时目录异常")
    node["stage"] = folder
    transfer(ssh, ip, folder, KIT, sources, root, packages)
    remote(node, master, "check")


def transfer(transport, ip, folder, kit, sources, root, packages):
    # Only transfer explicit artifact paths. Never include SSH keys or kubeconfigs.
    with sp.Popen(["tar", "-cf", "-", "-C", kit, *sources, "-C", root, *packages], stdout=sp.PIPE) as src:
        try:
            run(*transport(ip, ["tar", "-C", folder, "-xf", "-"]), stdin=src.stdout, timeout=900)
        finally:
            src.stdout.close()
        require(src.wait() == 0, "发送离线包失败")


def cleanup(targets):
    for node in targets:
        folder = node.get("stage", "")
        if re.fullmatch(r"/var/tmp/sealos-join\.[a-zA-Z0-9]{10}", folder):
            try:
                run(*ssh(node["ip"], ["python3", "-c", "import shutil,sys; shutil.rmtree(sys.argv[1])",
                                     folder]), timeout=60)
            except (OSError, sp.SubprocessError):
                print("未清理本次暂存目录", node["ip"], folder, file=sys.stderr)


def finalize_kubelet(who, ip, role):
    # A kubelet restarted before its first serving certificate is issued
    # abandons that CSR. Complete the current handshake before changing DNS.
    enabled = read(*ssh(who["ip"], ["awk", "/^serverTLSBootstrap:/ {print $2}",
                                     "/var/lib/kubelet/config.yaml"]), timeout=30)
    if enabled == "true":
        print("先验证运行中的 kubelet 证书", who["ip"], flush=True)
        serving(who)
    if role == "worker":
        who["worker_admin_sha"] = host.digest(Path(CONFIG))
    remote(who, ip, "dns-stop")
    remote(who, ip, "tls")
    serving(who)


def finish_add(ip, job, retry=False):
    uid, nodes = guard(ip)
    require(job["uid"] == uid and job["master"] == ip, "扩容记录与当前集群不一致")
    for who in job["targets"]:
        n = nodes.get(who["ip"])
        require(match(who, n) and n["role"] == job["role"],
                f"节点尚未正确加入 {who['ip']}，请先检查 Sealos 及集群状态")
    for who in job["targets"]:
        if retry:
            remote(who, ip, "images")
        finalize_kubelet(who, ip, job["role"])
        if job["role"] == "worker":
            obj = get("node", who["name"])
            label = "node-role.kubernetes.io/worker"
            if label not in obj["metadata"]["labels"]:
                kube("label", "node", who["name"], label + "=worker",
                     "--resource-version=" + obj["metadata"]["resourceVersion"])
            print("Worker 角色已核对", who["ip"])
    run("kubectl", "wait", "nodes", "--all", "--for=condition=Ready", "--timeout=10m")
    verify(ip, [who["ip"] for who in job["targets"]])
    PENDING.unlink()
    cleanup(job["targets"])


def load_join_images(node, master):
    # kubeadm waits for kubelet. Retry inside the importer before that wait
    # can expire. The remote helper verifies machine-id and hashes each time.
    try:
        remote(node, master, "images")
    except sp.CalledProcessError as exc:
        if exc.returncode != 75:
            raise
        print("运行时工具写入冲突，自动重试本节点镜像导入", node["ip"], flush=True)
        remote(node, master, "images")


def add(ip, addresses, role, plan, bootstrap_key=None, fingerprint=None, expected=None):
    require(not PENDING.exists(), "有未完成的扩容，请检查后运行 finish-add")
    require(not (STATE / "bootstrap.pending.json").exists(), "请先完成首节点安装验收")
    uid, nodes = guard(ip)
    require(expected is None or uid == expected, "扩容前集群 UID 与预期不一致")
    require(len(set(addresses)) == len(addresses) and not set(addresses).intersection(nodes),
            "新 IP 重复或已在集群中")
    require(all(n["ready"] for n in nodes.values()), "已有节点未就绪")
    require(KEY.is_file() and not KEY.is_symlink() and KEY.stat().st_mode & 0o077 == 0,
            "首个控制面的专用 SSH 密钥缺失或权限错误")
    host.check_sealos_cli(read("sealos", "version"))
    run("sealos", "inspect", kubernetes_image(), stdout=sp.DEVNULL)
    require("serverTLSBootstrap: true" in
            get("-n", "kube-system", "cm", "kubelet-config")["data"]["kubelet"].splitlines(),
            "请先启用集群 kubelet serving TLS bootstrap")
    names = host.files_to_send()
    verify(ip)
    staged = [a for a in addresses if os.path.lexists(rejoin.location(a))]
    if staged:
        require(role == "worker" and not plan, "已准备重加，请直接 add-worker，不混用 --plan")
    if bootstrap_key or fingerprint:
        require(bootstrap_key and fingerprint and len(addresses) == 1 and not plan,
                "首次 SSH 认证请对单台主机同时传入 --bootstrap-key 和 --host-fingerprint，不支持 --plan")
        access.bootstrap(ip, addresses[0], bootstrap_key, fingerprint, ssh, append_line)
    for address in staged:
        rejoin.consume(ip, address, ssh)
    cmd = add_command(role, addresses)
    targets = [{"ip": addr, "role": role} for addr in addresses]
    job = {"uid": uid, "master": ip, "role": role, "targets": targets}
    try:
        for node in targets:
            stage(ip, node, names)
        validate_targets(nodes, targets, role)
        print(shlex.join(cmd), flush=True)
        if plan:
            return
        for node in targets:
            remote(node, ip, "prepare")
        current_uid, current = guard(ip)
        require(current_uid == uid and current == nodes, "扩容前集群状态发生变化")
        with PENDING.open("x") as f:
            json.dump(job, f)
            f.flush()
            os.fsync(f.fileno())
    finally:
        if not PENDING.exists():
            cleanup(targets)

    # Watch for containerd during join. Never replay sealos add. Only the
    # explicit remote temporary failure (EX_TEMPFAIL) allows reimport.
    started = []
    try:
        for node in targets:
            started.append(node)
            remote(node, ip, "dns-start")
        with futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
            tasks = [pool.submit(load_join_images, node, ip) for node in targets]
            run(*cmd, sealos_log=True)
            for task in tasks:
                task.result()
    except BaseException:
        for node in started:
            try:
                remote(node, ip, "hosts-stop")
            except (OSError, RuntimeError, sp.SubprocessError):
                print("请复核本次临时主机名记录", node["ip"], node["stage"], file=sys.stderr)
        raise
    finally:
        if CLUSTER.is_file():
            CLUSTER.chmod(0o600)
    finish_add(ip, job)


def reset_or_reinstall(args):
    ip, expected = args.master_ip, args.expect_cluster_uid
    require(args.plan or expected, "先使用 --plan 核对目标，再传 --expect-cluster-uid 确认删除")
    if reset.JOURNAL.exists():
        # A pending reset may already have restored host defaults. Finish it
        # without expecting live Kubernetes settings. install() checks again.
        reset.pending(ip, expected, args.plan)
    else:
        uid, nodes = guard(ip)
        require(len(nodes) == 1 and nodes[ip]["role"] == "master", "仅支持单 Master 集群重置")
        require(expected is None or expected == uid, "目标集群 UID 不匹配，未执行清理")
        volumes = get("pv")["items"] + get("pvc", "-A")["items"]
        print("目标 Master", ip, "kube-system UID", uid, "PV/PVC 总计", len(volumes),
              "将删除集群、工作负载和 etcd 数据", flush=True)
        require(not volumes or args.plan or args.allow_storage_loss,
                "存在 PV/PVC，拒绝清理。核对备份和存储回收策略后才可使用 --allow-storage-loss")
        if args.action == "reinstall":
            check_host(ip, "reinstall", live=True)
            rejoin.precheck(ip, uid, ssh)
        reset.execute(ip, uid, get("svc", "-A")["items"], args.plan, args.allow_storage_loss)
    if not args.plan and args.action == "reinstall":
        print("开始离线重装", flush=True)
        install(ip)
        current, _ = guard(ip)
        require(current != expected, "新集群 UID 未改变")
        print("reinstall 完成，原 UID", expected, "新 UID", current)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("check", "install", "setup-nfs", "resume", "verify", "install-k9s",
                 "add-master", "add-worker", "finish-add", "remove-worker", "reset", "reinstall"):
        sub = actions.add_parser(name, allow_abbrev=False)
        sub.add_argument("--master-ip", type=ipv4, required=True, help="首个 Master 的私网地址")
        if name in ("check", "install", "setup-nfs"):
            nfs_server.arguments(sub)
        if name == "setup-nfs":
            sub.add_argument("--restart-nfs-if-idle", action="store_true",
                             help="仅已有托管服务缺少 nfsd/cld 时，允许在确认无卷、数据和客户端后重启 NFS 一次")
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--check-only", "--plan", action="store_true", help="只读核对单机、存储及 RPC 辅助服务修复计划")
            mode.add_argument("--verify-rw", action="store_true", help="补齐本机 NFS 依赖，复验默认 PVC 写入、重挂和归档")
        if name in ("check", "install"):
            sub.add_argument("--offline-dir", type=Path,
                             help="单机首装或预检，扫描四个本地分包和同名 .sha256。安装后保留任务目录中的 sealos-kit/")
            sub.add_argument("--run-dir", type=Path, help="配合 --offline-dir 使用的全新绝对路径，默认在 /opt/sealos-release 下创建")
        if name == "install":
            sub.add_argument("--check-only", action="store_true", help="配合 --offline-dir 仅预检，等价于 check --offline-dir")
            sub.add_argument("--isolate", action="store_true", help="单机分包正式首装默认隔离公网，预检不启用")
        if name == "check":
            sub.add_argument("--before-reset", action="store_true", help="双机检查时附加重置清单和依赖预演")
            sub.add_argument("--worker-ip", type=ipv4, help="同时检查当前集群的 Worker，不移除节点")
        if name in ("reset", "reinstall"):
            if name == "reset":
                sub.add_argument("--offline-dir", type=Path, help="本地四分包，校验后自动生成临时清理目录")
                sub.add_argument("--run-dir", type=Path, help="配合 --offline-dir 保存清理报告的全新目录")
            sub.add_argument("--plan", "--dry-run", action="store_true", help="预演并显示目标集群 UID")
            sub.add_argument("--expect-cluster-uid", help="确认要删除的 kube-system UID")
            sub.add_argument("--allow-storage-loss", action="store_true", help="允许删除带有 PV/PVC 的集群")
        if name == "remove-worker":
            sub.add_argument("--prepare-rejoin", action="store_true", help="为重装后重新加入暂存限时授权")
            sub.add_argument("--retire-key", action="append", default=[],
                             help="回收额外的历史部署公钥，指定已核实的 SHA256 指纹，可重复")
            sub.add_argument("--ip", type=ipv4, required=True, help="单个待移除 Worker 的内网 IP")
            sub.add_argument("--plan", "--dry-run", action="store_true", help="预演并核对节点 UID")
            sub.add_argument("--cancel", action="store_true", help="核实尚未删除后，撤销本次封锁")
            sub.add_argument("--expect-node-uid", help="确认本次移除的 Worker UID")
        if name.startswith("add-"):
            sub.add_argument("--bootstrap-key", type=Path, help="可选，目标节点初始登录密钥的本地路径")
            sub.add_argument("--host-fingerprint", help="可选，云控制台核验过的 Ed25519 SHA256 指纹")
            sub.add_argument("--ips", nargs="+", type=ipv4, required=True)
            sub.add_argument("--plan", action="store_true", help="暂存、核验后清理，不安装或加节点")
            sub.add_argument("--expect-cluster-uid", help="可选，校验扩容前原集群 UID")
            sub.add_argument("--isolate", action="store_true", help="对原 Master 和新增节点临时隔离公网并写报告")
            sub.add_argument("--run-dir", type=Path, help="独立扩容验收目录，自动启用公网隔离")
            sub.add_argument("--basic", action="store_true", help="仅执行常规扩容检查，适用于有业务或存储的现有集群")
            if name == "add-worker":
                sub.add_argument("--test-nfs", action="store_true",
                                 help="单机扩至双机，隔离公网，验证 K9s 与临时 NFS 跨节点读写并写报告")
        if name == "install-k9s":
            sub.add_argument("--replace", action="store_true", help="备份并替换 /usr/local/bin/k9s")
        if name == "verify":
            sub.add_argument("--test-nfs", action="store_true", help="独立复验原双机集群，隔离公网并临时测试 NFS")
            sub.add_argument("--worker-ip", type=ipv4, help="--test-nfs 的现有 Worker 地址")
            sub.add_argument("--run-dir", type=Path, help="--test-nfs 验收报告的新目录")
            sub.add_argument("--nfs-server", help="用于临时动态 PVC 验收的 NFS IPv4 地址")
            sub.add_argument("--nfs-share", help="用于验收的专用 NFSv4.1 共享路径")
            sub.add_argument("--k9s-ui", action="store_true", help="核对只读 K9s 节点和系统 Pod 界面")
            sub.add_argument("--smoke", action="store_true", help="创建临时资源逐节点验证数据路径")
    args = parser.parse_args()
    if args.action == "setup-nfs":
        options = nfs_server.options(args, parser)
        if args.external_nfs and args.verify_rw:
            parser.error("外部共享请用 verify --nfs-server 和 --nfs-share 另行验收")
        host.linux()
        return nfs_server.setup(options, preview=args.check_only, verify_rw=args.verify_rw)
    if args.action == "verify":
        if args.test_nfs:
            if not args.worker_ip or args.nfs_server or args.nfs_share or args.smoke or args.k9s_ui:
                parser.error("verify --test-nfs 需要 --worker-ip，仅用于独立双机临时 NFS 复验")
            import lifecycle
            return lifecycle.verify_storage(args)
        if args.worker_ip or args.run_dir:
            parser.error("verify --worker-ip 和 --run-dir 仅用于 --test-nfs")
    if args.action == "reset":
        if args.offline_dir is not None:
            import lifecycle
            return lifecycle.split_reset(args)
        if args.run_dir:
            parser.error("reset --run-dir 需要 --offline-dir")
    if args.action.startswith("add-"):
        import lifecycle
        if lifecycle.managed(args):
            return lifecycle.expand(args)
    if args.action in ("check", "install"):
        storage = nfs_server.options(args, parser)
        if args.offline_dir is not None:
            if args.action == "check" and (args.worker_ip or args.before_reset):
                parser.error("--offline-dir 仅用于首台空机，不能与 --worker-ip 或 --before-reset 同用")
            # The staged install runs under the usual cluster lock. Never hold it
            # while launching the separate media workflow or its child commands.
            import fresh
            return fresh.single_master(args.master_ip, args.offline_dir, args.run_dir,
                                       check_only=args.action == "check" or args.check_only, storage=storage)
        if args.run_dir or (args.action == "install" and (args.check_only or args.isolate)):
            parser.error("单机 --run-dir、--check-only 和 --isolate 需要 --offline-dir。旧完整包预检请使用 check")
    host.linux()
    if args.action in ("reset", "reinstall", "remove-worker") and official.selected(BASE):
        require(kubernetes_image() == K8S_IMAGE,
                "当前清理工具只校验过原始集群镜像，请使用匹配目标版本且已验签的清理工具，未执行删除")
    ip = args.master_ip
    if args.action == "verify":
        require(bool(args.nfs_share) == bool(args.nfs_server), "请同时指定 --nfs-server 和 --nfs-share")
        verify(ip, list(guard(ip)[1]) if args.smoke else [])
        if args.k9s_ui:
            k9s_tool.verify_view("nodes", [n["name"] for n in inventory().values()], CONFIG)
            pods = [p["metadata"]["name"] for p in get("pods", "-A")["items"]
                    if p["metadata"]["namespace"] in ("kube-system", "ingress-nginx")
                    and not p["metadata"].get("deletionTimestamp") and p["status"]["phase"] == "Running"]
            k9s_tool.verify_view("pods", pods, CONFIG)
        if args.nfs_server:
            import storage_check
            storage_check.test(ip, guard(ip)[1], args.nfs_server, args.nfs_share, CONTROLLER, CONFIG)
        return
    if args.action == "check":
        require(not args.before_reset or args.worker_ip, "--before-reset 需要已有集群和 --worker-ip")
        check_environment(ip, args.worker_ip)
        if args.before_reset:
            require(kubernetes_image() == K8S_IMAGE, "清理前请使用与原集群匹配的受支持镜像")
            plan = reset.check_inventory(ip)
            require(not {str(KEY), reset.SEALOS_PATH}.intersection(plan["present"]),
                    "部署前已有专用密钥或 Sealos，重置后不满足空机首装条件")
        return
    with open("/run/sealos-k8s-addon.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        import removal
        require(not removal.JOURNAL.exists() or args.action == "remove-worker",
                "有未完成的 Worker 移除，先检查成员状态并以原参数继续")
        if args.action in ("reset", "reinstall"):
            reset_or_reinstall(args)
        elif reset.JOURNAL.exists():
            raise RuntimeError("有未完成的 reset，请先用原始 UID 完成清理")
        elif args.action == "remove-worker":
            removal.remove(ip, args.ip, args.expect_node_uid, args.plan, args.cancel,
                           args.prepare_rejoin, args.retire_key)
        elif args.action == "install-k9s":
            guard(ip)
            k9s_tool.install(replace=args.replace)
        elif args.action == "finish-add":
            finish_add(ip, json.loads(PENDING.read_text()), retry=True)
        elif args.action.startswith("add-"):
            add(ip, args.ips, args.action[4:], args.plan, args.bootstrap_key, args.host_fingerprint,
                args.expect_cluster_uid)
        else:
            install(ip, resume=args.action == "resume")


def main():
    try:
        cli()
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, StopIteration,
            sp.SubprocessError, tarfile.TarError) as exc:
        if os.geteuid() == 0 and PENDING.exists():
            print("保留未完成的扩容记录。核对节点后使用 finish-add，勿重复执行 add。", file=sys.stderr)
        sys.exit(f"操作失败 {exc}")


if __name__ == "__main__":
    main()
