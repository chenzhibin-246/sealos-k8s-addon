"""Read-only, stdlib only. Also run via 'python3 -I -B -' over verified SSH."""
import gzip
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys

GIB = 1024 ** 3
KCONFIG = """BPF BPF_EVENTS BPF_SYSCALL NET_CLS_BPF BPF_JIT NET_CLS_ACT NET_SCH_INGRESS
CRYPTO_SHA1 CRYPTO_USER_API_HASH CGROUPS CGROUP_BPF PERF_EVENTS SCHEDSTATS NETFILTER_XT_SET
IP_SET IP_SET_HASH_IP NETFILTER_XT_MATCH_COMMENT VXLAN GENEVE FIB_RULES""".split()
TOOLS = """ip ss modprobe iptables sysctl ssh ssh-keygen sshd openssl systemctl
bash curl tar sha256sum findmnt getconf""".split()
PORTS = {80, 443, 2379, 2380, 5000, 6443, 10250, 10257, 10259}


def remedy(item, role):
    """Give actionable instructions without changing a host during detection."""
    if item == "离线系统支持":
        return ("重装要求 Ubuntu 22.04 控制面，请核对节点角色。Rocky 9.0 可作 Worker。"
                if role == "reinstall" else "核对 /etc/os-release，使用与离线包依赖匹配的系统和架构。")
    for prefix, note in (
        ("Linux/root", "使用 Linux x86_64 主机并以 root 执行。"),
        ("Python", "离线安装 Python 3.9 或更高版本，再用对应解释器重试。"),
        ("可用 CPU", "增加可用 CPU 至少到 2 核，检查 CPU 亲和性限制。"),
        ("内存", "将可用内存增至 2 GiB 以上，完整组件建议至少 4 GiB。"),
        ("/var/", "用 df -h /var/lib /var/tmp 检查分区，扩容或迁移无关文件后重试。"),
        ("systemd", "使用以 systemd 为 PID 1 并启用 cgroup 的完整主机。"),
        ("swap", "用 swapon --show 核对交换设备，确认内存足够再停用并移除自动挂载。"),
        ("glibc", "确认系统为 glibc 发行版，补齐 getconf 和 glibc。"),
        ("Cilium", "核对 /boot/config-$(uname -r)，切换到支持所列内核选项的 5.10+ 内核。"),
        ("基础命令", "按上方缺失列表用本系统的离线软件源补齐命令，确认 root 的 PATH。"),
        ("overlay", "安装与运行内核匹配的模块，检查 modprobe -n overlay 和 modprobe -n br_netfilter。"),
        ("IPv4 转发", "已有节点请核对 sysctl net.ipv4.ip_forward 并按部署要求启用转发。空机安装会自动配置。"),
        ("主机名", "设置集群内唯一且符合 DNS 命名规则的小写主机名。"),
        ("本机私网地址", "用 ip -br -4 addr 确认本机私网地址，修正命令中的目标 IP。"),
        ("SSH", "检查 sshd -t、22 端口和受限的 root 公钥登录，保留现有管理连接。"),
        ("时间同步", "核对 timedatectl，配置可达的内网时间源并等时钟同步。"),
        ("K8s / Ingress", "用 ss -lntp 确认端口占用者，核对业务归属，优先使用空闲主机。"),
    ):
        if item.startswith(prefix):
            return note
    return "核对该项的检测值与要求，修复后重新执行 check。"


def read(*cmd):
    return subprocess.check_output(cmd, text=True, stdin=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=12).strip()


def config(release):
    path = Path("/boot/config-" + release)
    if path.is_file():
        return path.read_text()
    if Path("/proc/config.gz").is_file():
        with gzip.open("/proc/config.gz", "rt") as f:
            return f.read()
    return ""


def collect(ip):
    # Do not print raw sshd configuration, credentials, machine IDs or interfaces.
    info = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        k, _, v = line.partition("=")
        if k in ("ID", "VERSION_ID"):
            info[k] = v.strip('"\'')
    os_id = info["ID"]
    package_tools = {"ubuntu": ["apt-get", "dpkg", "dpkg-query"],
                     "rocky": ["dnf", "rpm", "rpmkeys"]}.get(os_id, [])
    missing = [cmd for cmd in TOOLS + package_tools if not shutil.which(cmd)]
    release = platform.release()
    cfg = config(release)
    enabled = set(re.findall(r"^CONFIG_(\w+)=[ym]$", cfg, re.M))
    mem = re.search(r"^MemTotal:\s+(\d+)\s+kB", Path("/proc/meminfo").read_text(), re.M)
    uname = socket.gethostname().lower()
    ports = set()
    for row in read("ss", "-H", "-lnt").splitlines() if "ss" not in missing else ():
        addr = row.split()[3].rsplit(":", 1)[-1]
        if addr.isdigit():
            ports.add(int(addr))
    sshd = {}
    if "sshd" not in missing:
        read("sshd", "-t")
        sshd = dict(l.split(" ", 1) for l in read("sshd", "-T").splitlines() if " " in l)
    addresses = read("ip", "-o", "-4", "addr", "show", "scope", "global") if "ip" not in missing else ""
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    cgroups = any(r.split()[4].startswith("/sys/fs/cgroup") and
                  r.split(" - ", 1)[1].split()[0] in ("cgroup", "cgroup2") for r in mounts)
    modules = []
    for mod in ("overlay", "br_netfilter"):
        if Path("/sys/module", mod).is_dir():
            continue
        if "modprobe" in missing or subprocess.run(
                ["modprobe", "-n", mod], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10).returncode:
            modules.append(mod)
    sync = "unknown"
    if shutil.which("timedatectl"):
        try:
            sync = read("timedatectl", "show", "-p", "NTPSynchronized", "--value")
        except (OSError, subprocess.SubprocessError):
            pass
    return dict(os=os_id, version=info["VERSION_ID"], arch=platform.machine(),
                linux=platform.system() == "Linux", root=os.geteuid() == 0,
                python=list(sys.version_info[:2]), cpu=len(os.sched_getaffinity(0)),
                ram=int(mem[1]) * 1024 if mem else 0, disk=shutil.disk_usage("/var/lib").free,
                staging=shutil.disk_usage("/var/tmp").free,
                pid1=Path("/proc/1/comm").read_text().strip(), cgroups=cgroups,
                swap=len(Path("/proc/swaps").read_text().splitlines()) > 1,
                release=release, config=bool(cfg), missing_config=sorted(set(KCONFIG) - enabled),
                tools=missing, sync=sync, name=uname, modules=modules,
                forward=Path("/proc/sys/net/ipv4/ip_forward").read_text().strip(),
                glibc=read("getconf", "GNU_LIBC_VERSION") if "getconf" not in missing else "",
                address=bool(re.search(r"\binet " + re.escape(ip) + "/", addresses)),
                ports=sorted(ports & PORTS), ssh=22 in ports and
                sshd.get("permitrootlogin") in ("yes", "prohibit-password", "without-password")
                and sshd.get("pubkeyauthentication") == "yes")


def evaluate(facts, role, managed, minimum_stage=0, strict=False):
    """Use the same minimums as the pinned fresh-install and reset checks."""
    f = facts
    rows = []
    def test(ok, label, value, warn=False):
        rows.append(("PASS" if ok else ("WARN" if warn else "FAIL"), label, str(value)))

    test(f["linux"] and f["root"] and f["arch"] == "x86_64", "Linux/root/架构",
         f"{f['arch']} root={f['root']}")
    os_name = f["os"] + " " + f["version"]
    allowed = {"ubuntu 22.04"} if role == "reinstall" else {"ubuntu 22.04", "rocky 9.0"}
    test(os_name in allowed, "离线系统支持", os_name + " / " + ", ".join(sorted(allowed)))
    test(tuple(f["python"]) >= (3, 9), "Python >= 3.9", ".".join(map(str, f["python"])))
    test(f["cpu"] >= 2, "可用 CPU >= 2", f["cpu"])
    test(f["ram"] >= 2 * GIB, "内存 >= 2 GiB", f"{f['ram']/GIB:.2f} GiB")
    if 2 * GIB <= f["ram"] < 4 * GIB:
        test(False, "内存余量", "运行全部插件时建议增加内存", True)
    if role == "reinstall":
        test(f["disk"] >= 8 * GIB, "/var/lib 重置空间 >= 8 GiB", f"{f['disk']/GIB:.1f} GiB")
    else:
        test(f["disk"] >= 10 * GIB, "/var/lib 可用空间", f"{f['disk']/GIB:.1f} GiB，至少 10 GiB", not strict)
    if minimum_stage:
        test(f["staging"] >= minimum_stage, "/var/tmp 暂存空间",
             f"{f['staging']} 字节可用，至少需要 {minimum_stage} 字节")
    test(f["pid1"] == "systemd" and f["cgroups"], "systemd / cgroup",
         f"{f['pid1']} / {f['cgroups']}")
    test(not f["swap"], "swap", "已启用，请先关闭" if f["swap"] else "已关闭")
    test(f["glibc"].startswith("glibc "), "glibc", f["glibc"] or "无法确认")
    kernel = re.match(r"(\d+)\.(\d+)", f["release"])
    test(kernel and tuple(map(int, kernel.groups())) >= (5, 10), "Cilium 内核 >= 5.10", f["release"])
    test(not f["missing_config"], "Cilium 内核选项",
         (", ".join(f["missing_config"]) or "通过") if f["config"] else "无法读取内核配置",
         not f["config"])
    test(not f["tools"], "基础命令", ", ".join(f["tools"]) or "齐全")
    test(not f["modules"], "overlay / br_netfilter", ", ".join(f["modules"]) or "已加载或可加载", not strict)
    test(f["forward"] == "1", "IPv4 转发", f["forward"], not managed)
    test(re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", f["name"]), "主机名", f["name"])
    test(f["address"], "本机私网地址", "已匹配" if f["address"] else "地址不在本机网卡")
    test(f["ssh"], "SSH 22 / root 公钥认证", "已监听并允许" if f["ssh"] else "请核对 sshd")
    test(f["sync"] == "yes", "时间同步", f["sync"], True)
    if managed:
        rows.append(("INFO", "现有节点", "清理后另行检查空机、容器运行时及端口释放"))
    else:
        test(not f["ports"], "K8s / Ingress 端口", f["ports"] or "空闲")
    return rows


if __name__ == "__main__":
    os.environ.update(PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", LC_ALL="C")
    print(json.dumps(collect(sys.argv[1])))
