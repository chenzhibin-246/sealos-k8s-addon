"""Offline teardown of the pinned Cilium and kube-proxy stack on a dedicated host."""
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess as sp
import time

from offline import digest, read, require, run

# Executables from the pinned amd64 DaemonSets. Do not run arbitrary container files.
TOOLS = (
    ("cilium-agent", "usr/bin/cilium-dbg",
     "be95d5775562a2cd320968e32a51c4f197df1943210ddc9978f05124f7eb2293"),
    ("kube-proxy", "usr/local/bin/kube-proxy",
     "e26946c9c193ab66202217de6ae050cef8b4bfeaf55c6816477a201a4fdfd2a6"),
    ("kube-proxy", "usr/sbin/ipset",
     "b01a72d73d78bfc01c425b2a47aa5eda979d9ab0e6e32f0682c02cde1fd529d1"),
    ("kube-proxy", "usr/lib/x86_64-linux-gnu/libipset.so.13",
     "8ac64f04592dab3aa1eaa7c431580101ca0bbe71a6c827533914642131e4f756"),
)


def tools_env(folder):
    for _, source, sha in TOOLS:
        target = folder / Path(source).name
        require(not target.is_symlink() and digest(target) == sha,
                f"卸载工具与离线版本不符 {target.name}")
    return {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}",
            "LD_LIBRARY_PATH": str(folder)}


def stage_tools(folder):
    roots = {}
    for name, source, _ in TOOLS:
        if name not in roots:
            ids = read("crictl", "ps", "--name", f"^{name}$", "-q").splitlines()
            require(len(ids) == 1, f"需要唯一运行中的 {name} 容器以暂存卸载工具")
            pid = json.loads(read("crictl", "inspect", ids[0]))["info"]["pid"]
            require(isinstance(pid, int) and pid > 1, f"{name} PID 异常")
            roots[name] = Path(f"/proc/{pid}/root")
        target = folder / Path(source).name
        with (roots[name] / source).open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        target.chmod(0o700)
    env = tools_env(folder)
    require(read("kube-proxy", "--version", env=env) == "Kubernetes v1.33.6",
            "kube-proxy 版本不匹配")
    run("cilium-dbg", "post-uninstall-cleanup", "--help", env=env, stdout=sp.DEVNULL)
    run("ipset", "list", "-n", env=env, stdout=sp.DEVNULL)
    print("已校验 Cilium、kube-proxy 和 ipset 卸载工具", flush=True)


def check_ipvs(text, services, addresses):
    # kube-proxy --cleanup clears IPVS globally. Reject every unaccounted frontend.
    owned = set()
    for item in services:
        spec = item["spec"]
        for port in spec.get("ports", []):
            proto = port.get("protocol", "TCP")
            for ip in spec.get("clusterIPs", []):
                owned.add((proto, ip, port["port"]))
            if port.get("nodePort"):
                owned.update((proto, ip, port["nodePort"]) for ip in addresses)
    for line in text.splitlines()[3:]:
        if not line.strip() or line.lstrip().startswith("->"):
            continue
        front = re.fullmatch(r"(TCP|UDP|SCTP)\s+([0-9A-Fa-f]{8}):([0-9A-Fa-f]{4})\s+.*", line)
        require(front and (front[1], str(ipaddress.IPv4Address(int(front[2], 16))),
                           int(front[3], 16)) in owned, f"存在非集群 IPVS 服务，拒绝清理 {line}")


def network_scope(services):
    addresses = {a["local"] for dev in json.loads(read("ip", "-j", "-4", "addr"))
                 for a in dev["addr_info"] if a["scope"] == "global"}
    check_ipvs(Path("/proc/net/ip_vs").read_text(), services, addresses)
    namespaces = [line.split()[0] for line in read("ip", "netns", "list").splitlines()]
    # Cilium's --all-state also cleans named namespaces. Only permit CNI sandboxes.
    paths = set()
    for sandbox in read("crictl", "pods", "-q").splitlines():
        info = json.loads(read("crictl", "inspectp", sandbox))["info"]
        for ns in info["runtimeSpec"]["linux"]["namespaces"]:
            if ns["type"] == "network" and ns.get("path"):
                paths.add(Path(ns["path"]).resolve())
    for name in namespaces:
        require(re.fullmatch(r"cni-[a-f0-9-]+", name) and Path("/run/netns", name) in paths,
                f"无法确认网络命名空间归属 {name}")
    return namespaces


def chain_commands(saved):
    """Remove references before chains. Never flush a built-in chain or replay a table."""
    for block in re.split(r"(?m)^\*", saved)[1:]:
        table, *lines = block.splitlines()
        chains = [s[1:].split()[0] for s in lines if s.startswith((":KUBE-", ":CILIUM_"))]
        if not chains:
            continue
        for line in lines:
            if line.startswith("-A "):
                args = shlex.split(line)
                if args[1] not in chains and any(a in ("-j", "-g") and b in chains
                                                for a, b in zip(args, args[1:])):
                    yield ("-t", table, "-D", *args[1:])
        for action in ("-F", "-X"):
            for chain in chains:
                yield ("-t", table, action, chain)


def routes():
    rules = read("ip", "rule")
    if re.search(r"^100:\s+from all lookup local$", rules, re.M):
        if not re.search(r"^0:\s+from all lookup local$", rules, re.M):
            run("ip", "rule", "add", "pref", "0", "lookup", "local")
        run("ip", "rule", "del", "pref", "100", "lookup", "local")
    if re.search(r"^9:\s+from all fwmark 0x200/0xf00 lookup 2004$", rules, re.M):
        run("ip", "rule", "del", "pref", "9", "fwmark", "0x200/0xf00", "table", "2004")
    for line in read("ip", "route", "show", "table", "all").splitlines():
        if line.startswith("local default dev lo table 2004 "):
            run("ip", "route", "del", "local", "default", "dev", "lo", "table", "2004")


def old_nft_only(output):
    errors = [s for s in output.splitlines() if s.startswith(("E", "F"))]
    return (any("nft version must be v1.0.1 or later (got nftables v0.9.8" in s for s in errors)
            and all(("Error cleaning up nftables rules" in s and
                     "nft version must be v1.0.1 or later (got nftables v0.9.8" in s)
                    or ('encountered an error while tearing down rules' in s and
                        ('"Error running ProxyServer"' in s or '"command failed"' in s))
                    for s in errors))


def busy_proxy_sets(output):
    """The nft compat layer can release its ipset references asynchronously."""
    errors = [s for s in output.splitlines() if s.startswith(("E", "F"))]
    sets = re.findall(r"error destroying set ([^,\s]+),", output)
    return (bool(sets) and all(re.fullmatch(r"KUBE-[A-Z0-9-]+", name) for name in sets)
            and "Set cannot be destroyed: it is in use by a kernel component" in output
            and any('"Error removing ipset"' in s for s in errors)
            and all('"Error removing ipset"' in s or old_nft_only(s)
                    or ("encountered an error while tearing down rules" in s and
                        ('"Error running ProxyServer"' in s or '"command failed"' in s))
                    for s in errors))


def cleanup_proxy(env, *, worker=True):
    for delay in (0, 1, 2, 4):
        if delay:
            print(f"集群 ipset 暂被内核引用，{delay} 秒后复核并重试 kube-proxy 清理", flush=True)
            time.sleep(delay)
            # Never repeat a global IPVS cleanup if a new frontend appeared.
            require(not Path("/proc/net/ip_vs").read_text().splitlines()[3:],
                    "重试清理前 IPVS 出现新服务，停止操作")
        proc = sp.run(["kube-proxy", "--cleanup"], env=env, text=True, timeout=60,
                      stdout=sp.PIPE, stderr=sp.STDOUT)
        if not proc.returncode:
            return
        if (proc.returncode != 1 or Path("/proc/net/ip_vs").read_text().splitlines()[3:]
                or re.search(r"(?i)kube|cilium", read("nft", "list", "tables"))):
            break
        # EL9.0 probes the unused native nftables backend in IPVS mode.
        # A busy set is never accepted as success, even with this warning.
        if worker and old_nft_only(proc.stdout):
            print("已确认 nft 0.9.8 无原生 kube-proxy 表且 IPVS 已清空，继续检查兼容链")
            return
        if not busy_proxy_sets(proc.stdout):
            break
    raise RuntimeError("kube-proxy 清理失败 " + proc.stdout[-2400:])


def cleanup(folder, namespaces, worker=False):
    env = tools_env(folder)
    require(set(line.split()[0] for line in read("ip", "netns", "list").splitlines())
            <= set(namespaces), "重置期间出现其他网络命名空间")
    for name in namespaces:
        if Path("/run/netns", name).exists():
            require(not read("ip", "netns", "pids", name), f"命名空间仍在使用 {name}")
    cleanup_proxy(env, worker=worker)
    # The pidfile contains the container PID (often 1), never signal that host PID.
    Path("/run/cilium/cilium.pid").unlink(missing_ok=True)
    run("cilium-dbg", "post-uninstall-cleanup", "--all-state", "--force", env=env)
    for name in namespaces:
        if Path("/run/netns", name).exists():
            run("ip", "netns", "del", name)
    for tool in ("iptables", "ip6tables"):
        for args in chain_commands(read(tool + "-save")):
            run(tool, "-w", "5", *args)
    for name in read("ipset", "list", "-n", env=env).splitlines():
        if name.startswith(("KUBE-", "cilium")):
            run("ipset", "destroy", name, env=env)
    routes()
    for path in ("/run/cilium/cgroupv2", "/var/lib/containers/storage/overlay"):
        if path in read("findmnt", "-rn", "-o", "TARGET").splitlines():
            run("umount", path)
    require(not re.search(r"(?m)^(KUBE-|cilium)", read("ipset", "list", "-n", env=env)),
            "仍有集群 ipset")
    require(not Path("/proc/net/ip_vs").read_text().splitlines()[3:], "IPVS 未清空")
    require(not read("ip", "netns", "list") and
            not re.search(r"fwmark 0x200/0xf00 lookup 2004", read("ip", "rule")),
            "CNI 命名空间或策略路由未清空")
    require(not re.search(r": (cilium_|lxc[0-9a-f]+@|kube-ipvs0)", read("ip", "-o", "link")),
            "仍有集群接口")
    for cmd in (("iptables-save",), ("ip6tables-save",), ("nft", "list", "ruleset")):
        require(not re.search("KUBE-|CILIUM_", read(*cmd)), "仍有集群网络规则")
    require(not any(Path("/sys/fs/bpf/tc/globals").glob("cilium*")), "仍有 Cilium BPF 映射")
    print("已清理 CNI、IPVS、ipset、BPF 和集群专用网络规则", flush=True)
