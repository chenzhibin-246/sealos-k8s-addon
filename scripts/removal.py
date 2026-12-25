"""Remove one idle Worker using Sealos. Never evict workloads or delete a Master."""
import json
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile

import cluster as c
import rejoin
from offline import KEY, KIT, STATE, digest, ipv4, read, require, run

JOURNAL = STATE / "remove.pending.json"
DAEMONS = {"kube-proxy", "cilium", "cilium-envoy", "csi-nfs-node"}


def check_target(nodes, address, expected, plan):
    n = nodes.get(address)
    require(n and n["role"] == "worker" and n["ip"] == address, "只允许移除已登记的 Worker")
    require(all(item["ready"] for item in nodes.values()), "节点未全部 Ready")
    require((plan and expected is None) or (expected and n["uid"] == expected),
            "请先 --plan 核对，再用 --expect-node-uid 确认要移除的节点 UID")
    return n


def check_pods(target, items, attachments, volumes):
    name = target["name"]
    require(not any(a["spec"]["nodeName"] == name for a in attachments), "目标节点仍挂有卷")
    for pv in volumes:
        spec = pv["spec"]
        require(not {"local", "hostPath"}.intersection(spec),
                "集群存在本地 PV，先确认并迁移本地数据")
    pods = []
    for item in items:
        meta = item["metadata"]
        refs = [r for r in meta.get("ownerReferences", []) if r.get("controller")]
        mirror = meta["name"] == "kube-sealos-lvscare-" + name and \
            meta.get("annotations", {}).get("kubernetes.io/config.mirror")
        allowed = len(refs) == 1 and (
            (refs[0]["kind"] == "DaemonSet" and refs[0]["name"] in DAEMONS) or
            (mirror and refs[0]["kind"] == "Node" and refs[0]["uid"] == target["uid"]))
        require(meta["namespace"] == "kube-system" and allowed and
                not any("persistentVolumeClaim" in v or "ephemeral" in v
                        for v in item["spec"].get("volumes", [])),
                f"请先迁移或清理工作负载 {meta['namespace']}/{meta['name']}")
        pods.append(meta["name"])
    return sorted(pods)


def scope(target):
    return check_pods(target,
                      c.get("pods", "-A", "--field-selector=spec.nodeName=" + target["name"])["items"],
                      c.get("volumeattachments")["items"], c.get("pv")["items"])


def mirror_hash(target):
    name = "kube-sealos-lvscare-" + target["name"]
    pod = c.get("-n", "kube-system", "pod", name)
    meta = pod["metadata"]
    refs = [r for r in meta.get("ownerReferences", []) if r.get("controller")]
    mirror = meta.get("annotations", {}).get("kubernetes.io/config.mirror", "")
    require(meta["name"] == name and meta["namespace"] == "kube-system"
            and pod["spec"]["nodeName"] == target["name"] and len(refs) == 1
            and refs[0]["kind"] == "Node" and refs[0]["uid"] == target["uid"]
            and re.fullmatch("[0-9a-f]{32}", mirror), "无法锁定目标 Worker 的 lvscare 静态 Pod")
    return mirror


def call(job, action):
    ip, stage = job["target"]["ip"], job["stage"]
    require(re.fullmatch(r"/var/tmp/sealos-join\.[a-zA-Z0-9]{10}", stage), "临时目录异常")
    if action in ("stage", "finish"):
        files = ([c.host.ENTRY.name] if c.host.ENTRY else
                 ["scripts/worker.py", "scripts/offline.py", "scripts/reset_network.py"])
        src = sp.check_output(["tar", "-C", KIT, "-cf", "-", "--", *files])
        check = ("from pathlib import Path; import sys; p=Path(sys.argv[1]); "
                 "sys.exit(0 if p.resolve()==p and p.stat().st_uid==0 and "
                 "p.stat().st_mode & 0o077==0 and not (p/'scripts').is_symlink() else 1)")
        run(*c.ssh(ip, ["python3", "-B", "-c", check, stage]), timeout=20)
        sp.run(c.ssh(ip, ["tar", "-C", stage, "-xf", "-"]), input=src, check=True, timeout=60)
    run(*c.ssh(ip, ["python3", "-B", *c.host.staged_program(stage, removal=True), action]),
        input=json.dumps(job), timeout=300)


def services():
    return [{"spec": {k: svc["spec"].get(k, []) for k in ("clusterIPs", "ports")}}
            for svc in c.get("svc", "-A")["items"]]


def record(job):
    with JOURNAL.open("x") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(job, f)
        f.flush()
        os.fsync(f.fileno())


def finish(job):
    target = job["target"]
    uid, left = c.guard(job["master"])
    require(uid == job["uid"] and {k: v["uid"] for k, v in left.items()} == job["remaining"]
            and target["ip"] not in left and all(n["name"] != target["name"] and
            n["machine"] != target["machine"] for n in left.values()),
            "未确认目标已从 Sealos 和 Kubernetes 同步移除，拒绝清理")
    c.etcd(job["master"], left)
    call(job, "finish")
    c.verify(job["master"])
    if job.get("rejoin"):
        rejoin.stage(job["rejoin"], c.ssh)
    JOURNAL.unlink()
    c.cleanup([{"ip": target["ip"], "stage": job["stage"]}])
    print("Worker 已移除，剩余节点验收通过", target["ip"], target["uid"])


def cancel_pending(job):
    """Only undo a cordon if deletion has demonstrably not started."""
    uid, nodes = c.guard(job["master"])
    target = job["target"]
    before = {**job["remaining"], target["ip"]: target["uid"]}
    require(uid == job["uid"] and {a: n["uid"] for a, n in nodes.items()} == before and
            nodes[target["ip"]] == target and scope(target) == job["pods"],
            "集群成员或工作负载已改变，不能取消")
    c.verify(job["master"])
    call(job, "recheck")
    obj = c.get("node", target["name"])
    require(obj["metadata"]["uid"] == target["uid"] and obj["spec"].get("unschedulable"),
            "目标节点代次或调度状态变化")
    c.kube("patch", "node", target["name"], "--type=merge", "-p",
           json.dumps({"metadata": {"resourceVersion": obj["metadata"]["resourceVersion"]},
                       "spec": {"unschedulable": False}}))
    JOURNAL.unlink()
    c.cleanup([{"ip": target["ip"], "stage": job["stage"]}])
    print("已取消未执行的移除并恢复调度")


def remove(master, address, expected, plan=False, cancel=False, prepare_rejoin=False, retire=()):
    require(not retire or prepare_rejoin, "旧公钥回收需要 --prepare-rejoin")
    require(not c.PENDING.exists() and not (STATE / "bootstrap.pending.json").exists(),
            "请先处理现有安装或扩容任务")
    if JOURNAL.exists():
        job = json.loads(JOURNAL.read_text())
        require(not plan and (master, address, expected) ==
                (job["master"], job["target"]["ip"], job["target"]["uid"]), "已有其他移除任务")
        if cancel:
            cancel_pending(job)
            return
        print("核对剩余节点并继续清理，不重复调用 sealos delete")
        finish(job)
        return
    require(not cancel, "没有可取消的移除任务")
    uid, nodes = c.guard(master)
    target = check_target(nodes, address, expected, plan)
    if prepare_rejoin:
        c.check_host(master, "master", live=True)
        c.check_host(address, "worker", live=True, remote_host=True)
    name = target["name"]
    print("集群 UID", uid, "目标 Worker", address, name, "Node UID", target["uid"], flush=True)
    require(not c.get("node", name)["spec"].get("unschedulable"), "节点已被其他操作封锁")
    require(KEY.is_file() and KEY.resolve() == KEY and KEY.stat().st_mode & 0o077 == 0 and
            re.search(r"^\s+gitVersion: 5\.1\.1$", read("sealos", "version"), re.M),
            "需要原部署密钥及 Sealos 5.1.1")
    pods = scope(target)
    c.verify(master)
    folder = read(*c.ssh(address, ["mktemp", "-d", "/var/tmp/sealos-join.XXXXXXXXXX"]))
    require(re.fullmatch(r"/var/tmp/sealos-join\.[a-zA-Z0-9]{10}", folder), "临时目录异常")
    cordoned = False
    try:
        job = {"target": target, "uid": uid, "master": master, "stage": folder,
               "remaining": {a: n["uid"] for a, n in nodes.items() if a != address},
               "masters": [a for a, n in nodes.items() if n["role"] == "master"],
               "ca": digest(Path(c.CA)), "admin": digest(Path(c.CONFIG)),
               "pods": pods, "services": services(), "lvscare": mirror_hash(target)}
        call(job, "stage")
        if prepare_rejoin:
            job["rejoin"] = rejoin.check(master, target, retire, c.ssh)
            job["rejoin"]["cluster"] = uid
            print("已核实重加目标和待轮换部署公钥", address)
        cmd = ["sealos", "delete", "--cluster", "default", "--nodes", ipv4(address)]
        print("仅移除目标 Worker", *cmd, flush=True)
        if plan:
            return
        require(c.guard(master) == (uid, nodes) and scope(target) == pods, "节点或工作负载发生变化")
        c.kube("cordon", name)
        cordoned = True
        run("kubectl", "--kubeconfig", c.CONFIG, "drain", name, "--ignore-daemonsets",
            "--timeout=90s", timeout=120)
        require(c.guard(master) == (uid, nodes) and scope(target) == pods and
                c.get("node", name)["spec"].get("unschedulable"), "驱逐后节点或工作负载发生变化")
        job["services"] = services()
        require(mirror_hash(target) == job["lvscare"], "lvscare 静态 Pod 身份变化")
        call(job, "recheck")
        record(job)
        with tempfile.TemporaryFile() as confirm:
            # Sealos 5.1.1 prompts for the verified first master hostname.
            confirm.write((nodes[master]["name"] + "\n").encode("ascii"))
            confirm.seek(0)
            run(*cmd, stdin=confirm, sealos_log=True)
    finally:
        if c.CLUSTER.is_file() and not plan:
            c.CLUSTER.chmod(0o600)
        if not JOURNAL.exists():
            if cordoned and c.get("node", name)["metadata"]["uid"] == target["uid"]:
                c.kube("uncordon", name)
            c.cleanup([{"ip": address, "stage": folder}])
    finish(job)
