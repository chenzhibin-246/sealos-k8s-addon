"""Opt-in NFS CSI dynamic provisioning and remount check."""
from contextlib import ExitStack
from pathlib import PurePosixPath
import hashlib
import json
import re
import secrets

from offline import ipv4, read, require


def test(master, nodes, server, share, image, config):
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
        create({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": ns},
                "spec": {"nodeSelector": {"kubernetes.io/hostname": node},
                         "tolerations": [{"key": "node-role.kubernetes.io/control-plane",
                                          "operator": "Exists", "effect": "NoSchedule"}],
                         "automountServiceAccountToken": False, "restartPolicy": "Never",
                         "terminationGracePeriodSeconds": 10,
                         "securityContext": {"runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534},
                         "containers": [{"name": "check", "image": image, "imagePullPolicy": "Never",
                                         "command": ["sh", "-ec", cmd],
                                         "volumeMounts": [{"name": "storage", "mountPath": "/proof"}]}],
                         "volumes": [{"name": "storage", "persistentVolumeClaim": {"claimName": "proof"}}]}})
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
            require(output == marker, "NFS 读写标记不符")
            print("NFS CSI", name, node, "随机标记一致 Succeeded exit=0 SHA256",
                  hashlib.sha256(output.encode()).hexdigest(), flush=True)
        finally:
            local("delete", "pod", name, "--ignore-not-found", "--timeout=100s")

    print("NFS CSI 临时资源", ns, flush=True)
    with ExitStack() as cleanup:
        k("create", "namespace", ns)
        cleanup.callback(delete, "namespace", ns)
        create({"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass", "metadata": {"name": ns},
                "provisioner": "nfs.csi.k8s.io", "parameters": {"server": server, "share": share},
                "mountOptions": ["nfsvers=4.1", "proto=tcp"], "reclaimPolicy": "Delete",
                "volumeBindingMode": "Immediate"})
        cleanup.callback(delete, "storageclass", ns)
        create({"apiVersion": "v1", "kind": "PersistentVolumeClaim",
                "metadata": {"namespace": ns, "name": "proof"},
                "spec": {"storageClassName": ns, "accessModes": ["ReadWriteMany"],
                         "resources": {"requests": {"storage": "32Mi"}}}})
        try:
            local("wait", "--for=jsonpath={.status.phase}=Bound", "pvc/proof", "--timeout=150s")
            volume = local("get", "pvc", "proof", "-o", "jsonpath={.spec.volumeName}")
            require(volume and k("get", "pv", volume, "-o", "jsonpath={.spec.storageClassName}") == ns,
                    "PV 不属于本次测试")
            print("NFS CSI Bound", volume)
            use("writer", nodes[master]["name"], f"echo {marker} >/proof/test; sync; cat /proof/test")
            for index, node in enumerate(readers):
                use(f"reader-{index}", node, "cat /proof/test")
        finally:
            local("delete", "pvc", "proof", "--ignore-not-found", "--timeout=120s")
        if k("get", "pv", volume, "--ignore-not-found", "-o", "name"):
            k("wait", "--for=delete", "pv/" + volume, "--timeout=120s")
    print("NFS CSI 动态供给、重新挂载和回收通过", ns)
