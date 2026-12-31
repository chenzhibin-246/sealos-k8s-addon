"""Opt-in NFS CSI dynamic provisioning and remount check."""
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
import hashlib
import json
import os
import re
import secrets
import stat

from offline import ipv4, read, require, wait_for


def marker_digest(marker):
    return hashlib.sha256((marker + "\n").encode()).hexdigest()


def mounted_marker(output, source, readonly):
    """Read the actual mount in the probe container, not just the requested Pod spec."""
    mount, _, marker = output.partition("\n")
    fields = mount.split()
    mode = "ro" if readonly else "rw"
    require(len(fields) >= 4 and fields[:3] == [source, "/proof", "nfs4"]
            and {"vers=4.1", mode} <= set(fields[3].split(",")),
            f"测试 Pod 的实际 NFSv4.1 挂载来源或 {mode} 权限异常")
    print("测试 Pod 实际挂载 NFSv4.1", source, mode, flush=True)
    return marker


def check_marker(share, directory, marker, *, cleanup=False):
    """Only touch the single file created by this proof on the mounted disk."""
    root = Path(share)
    require(root.is_mount() and root.resolve() == root and
            re.fullmatch(r"(?:archived-)?pvc-[0-9a-f-]{36}", directory), "测试目录或挂载点异常")
    folder = os.open(root / directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(os.fstat(folder).st_dev == root.stat().st_dev and os.listdir(folder) == ["test"],
                "测试卷目录包含意外内容，拒绝清理")
        fd = os.open("test", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                    f.read(128) == (marker + "\n").encode(), "数据盘上的测试标记不匹配")
        if cleanup:
            os.unlink("test", dir_fd=folder)
            os.rmdir(root / directory)
    finally:
        os.close(folder)
    print("NFS 数据盘标记", directory, "SHA256", marker_digest(marker),
          "已核对并清理" if cleanup else "已核对", flush=True)


def test(master, nodes, server, share, image, config, *, permanent=None):
    if server != "127.0.0.1":
        ipv4(server)
    require(re.fullmatch(r"/[A-Za-z0-9._/-]*", share) and ".." not in PurePosixPath(share).parts,
            "需要绝对 NFS 共享路径")
    ns = "sealos-csi-" + secrets.token_hex(6)
    marker = secrets.token_hex(16)
    readers = [v["name"] for v in nodes.values() if v["role"] == "worker"] or [nodes[master]["name"]]

    def k(*args, **kwargs):
        return read("kubectl", "--kubeconfig", config, *args, timeout=220, **kwargs)

    def create(doc):
        k("create", "-f", "-", input=json.dumps(doc))

    def delete(kind, name):
        k("delete", kind, name, "--ignore-not-found", "--timeout=120s")

    def local(*args):
        return k("-n", ns, *args)

    def use(name, node, cmd):
        user = (10001 if name == "writer" else 10002) if permanent else 65534
        readonly = bool(permanent and name != "writer")
        if permanent:
            cmd = "grep ' /proof ' /proc/mounts; " + cmd
        create({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": ns},
                "spec": {"nodeSelector": {"kubernetes.io/hostname": node},
                         "tolerations": [{"key": "node-role.kubernetes.io/control-plane",
                                          "operator": "Exists", "effect": "NoSchedule"}],
                         "automountServiceAccountToken": False, "restartPolicy": "Never",
                         "terminationGracePeriodSeconds": 10,
                         "securityContext": {"runAsNonRoot": True, "runAsUser": user, "runAsGroup": user},
                         "containers": [{"name": "check", "image": image, "imagePullPolicy": "Never",
                                         "command": ["sh", "-ec", cmd],
                                         "volumeMounts": [{"name": "storage", "mountPath": "/proof",
                                                           "readOnly": readonly}]}],
                         "volumes": [{"name": "storage", "persistentVolumeClaim": {
                             "claimName": "proof", "readOnly": readonly}}]}})
        try:
            # A one-shot pod completes the actual I/O. Do not delete a sleeping
            # PID 1 after kubectl exec: that can leave a misleading Error event.
            local("wait", "--for=jsonpath={.status.phase}=Succeeded", "pod/" + name, "--timeout=195s")
            pod = json.loads(local("get", "pod", name, "-o", "json"))
            require(node == pod["spec"]["nodeName"], "Pod 调度结果不符")
            status = pod["status"]
            containers = status.get("containerStatuses", [])
            require(status["phase"] == "Succeeded" and len(containers) == 1
                    and containers[0]["name"] == "check" and containers[0]["restartCount"] == 0
                    and containers[0]["state"].get("terminated", {}).get("exitCode") == 0,
                    "NFS 读写任务未正常结束 " + name)
            output = local("logs", name, "-c", "check")
            if permanent:
                output = mounted_marker(output, f"{server}:{share}/{volume}", readonly)
            require(output == marker, "NFS 读写标记不符")
            print("NFS CSI", name, node, "随机标记一致 Succeeded exit=0 SHA256",
                  marker_digest(output), flush=True)
        finally:
            local("delete", "pod", name, "--ignore-not-found", "--timeout=100s")

    print("NFS CSI 临时资源", ns, flush=True)
    with ExitStack() as cleanup:
        k("create", "namespace", ns)
        cleanup.callback(delete, "namespace", ns)
        if not permanent:
            create({"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass", "metadata": {"name": ns},
                    "provisioner": "nfs.csi.k8s.io", "parameters": {"server": server, "share": share},
                    "mountOptions": ["nfsvers=4.1", "proto=tcp"], "reclaimPolicy": "Delete",
                    "volumeBindingMode": "Immediate"})
            cleanup.callback(delete, "storageclass", ns)
        # Deliberately omit storageClassName to exercise admission defaulting.
        choose = {} if permanent else {"storageClassName": ns}
        create({"apiVersion": "v1", "kind": "PersistentVolumeClaim",
                "metadata": {"namespace": ns, "name": "proof"},
                "spec": {**choose, "accessModes": ["ReadWriteMany"],
                         "resources": {"requests": {"storage": "32Mi"}}}})
        try:
            local("wait", "--for=jsonpath={.status.phase}=Bound", "pvc/proof", "--timeout=150s")
            volume = local("get", "pvc", "proof", "-o", "jsonpath={.spec.volumeName}")
            require(volume and k("get", "pv", volume, "-o", "jsonpath={.spec.storageClassName}") == (permanent or ns),
                    "PV 不属于本次测试")
            if permanent:
                uid = local("get", "pvc", "proof", "-o", "jsonpath={.metadata.uid}")
                pv = json.loads(k("get", "pv", volume, "-o", "json"))["spec"]
                attrs = pv["csi"]["volumeAttributes"]
                require(re.fullmatch(r"pvc-[0-9a-f-]{36}", volume) and volume == "pvc-" + uid
                        and pv["claimRef"]["uid"] == uid
                        and pv["csi"]["driver"] == "nfs.csi.k8s.io" and attrs["server"] == server
                        and attrs["share"] == share and attrs["onDelete"] == "archive",
                        "默认测试卷身份、共享或归档策略异常")
            print("NFS CSI Bound", volume)
            use("writer", nodes[master]["name"], f"umask 022; echo {marker} >/proof/test; sync; cat /proof/test")
            if permanent:
                check_marker(share, volume, marker)
                # A deleted writer Pod alone does not prove kubelet has unmounted its volume.
                wait_for("本机写入卷卸载 " + volume,
                         lambda: volume not in Path("/proc/self/mountinfo").read_text(), 90)
                print("写入卷已卸载，开始只读重挂", volume, flush=True)
            for index, node in enumerate(readers):
                use(f"reader-{index}", node, "cat /proof/test")
        finally:
            local("delete", "pvc", "proof", "--ignore-not-found", "--timeout=120s")
        if k("get", "pv", volume, "--ignore-not-found", "-o", "name"):
            k("wait", "--for=delete", "pv/" + volume, "--timeout=120s")
        if permanent:
            require(not os.path.lexists(Path(share) / volume), "回收后原测试卷目录仍存在")
            check_marker(share, "archived-" + volume, marker, cleanup=True)
            print("NFS CSI 默认存储类、数据盘落点和归档已核对，已回收本次测试目录", permanent)
    print("NFS CSI 动态供给、重新挂载和回收通过", ns)
