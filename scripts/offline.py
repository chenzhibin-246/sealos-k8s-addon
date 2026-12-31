"""共享的离线节点操作。只在本机执行，由 cluster.py 协调。"""
import argparse
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess as sp
import sys
import tarfile
import tempfile
import time

# Populated only by the single-file build, never by operator environment variables.
ENTRY = globals().get("__entry__")
EMBEDDED = globals().get("__embedded__")
KIT = ENTRY.parent if ENTRY else Path(__file__).resolve().parents[1]


def resource(name):
    if EMBEDDED is not None:
        return EMBEDDED[name]
    return (KIT / "scripts" / name).read_text()


def staged_program(folder, removal=False):
    if ENTRY:
        return [str(Path(folder) / ENTRY.name), "_remove" if removal else "_join"]
    return [str(Path(folder) / "scripts" / ("worker.py" if removal else "offline.py"))]


BASE = KIT / "sealos-k8s-offline"
BUNDLE = BASE / "offline-bundle"
DEPS = KIT / "host-packages"
CHECK = BASE / "check-single-node-host.sh"
MANIFEST = "8aff53f822c3bc35f972849300b99d2b436d4b3f72ee75c60b8c36ac47f04764"
STATE = Path("/var/lib/sealos-k8s-setup")
KEY = Path("/root/.ssh/id_sealos-install")
SYSCTL = Path("/etc/sysctl.d/99-sealos-k8s-preflight.conf")
# Also used for the opt-in permanent Jammy server. Never a generic node dependency.
NFS_DEB = "nfs-kernel-server_2.6.1-1ubuntu1.2_amd64.deb"
NFS_SHA = "45d38cb8e10bfa42aba149067a6ed31b1741e679a5903f3b3c164b1a93dfc35c"
FORWARD = "net.ipv4.ip_forward = 1\n"
CILIUM_REPOS = {"cilium": "quay.io/cilium/cilium",
                "cilium-operator": "quay.io/cilium/operator-generic",
                "cilium-envoy": "quay.io/cilium/cilium-envoy"}
IMAGES = ("ingress-nginx-controller", "ingress-nginx-webhook-certgen", "k8s-addon-images-amd64")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


_SENSITIVE = re.compile(
    r"token|password|passwd|certificate[-_ ]?key|kubeadm\s+join|sha256:[a-f0-9]{64}"
    r"|\b[a-z0-9]{6}\.[a-z0-9]{16}\b|\b[a-f0-9]{64}\b", re.I)


def run(*cmd, capture=False, sealos_log=False, **kwargs):
    if sealos_log:
        # kubeadm can print its join command and credentials on either stream.
        with sp.Popen(cmd, stdout=sp.PIPE, stderr=sp.STDOUT, text=True,
                      errors="replace", **kwargs) as proc:
            for line in proc.stdout:
                if not _SENSITIVE.search(line):
                    print(line, end="", flush=True)
            if proc.wait():
                raise sp.CalledProcessError(proc.returncode, cmd)
        return
    if capture:
        kwargs["stdout"] = sp.PIPE
    # execve(2) can race Sealos writing its binaries. ETXTBSY means that
    # exec never started, so even a non-idempotent command hasn't run yet.
    for attempt in range(9):
        try:
            result = sp.run(cmd, text=True, check=True, **kwargs)
            return result.stdout.strip() if capture else None
        except OSError as exc:
            if exc.errno != errno.ETXTBSY or cmd[0] not in ("ctr", "crictl") or attempt == 8:
                raise
            print(f"{cmd[0]} 正在写入，等待后重试 {attempt + 1}/8", flush=True)
            time.sleep(min(0.25 * 2**attempt, 4))


def read(*cmd, **kwargs):
    return run(*cmd, capture=True, **kwargs)


def wait_for(label, probe, timeout=180):
    until = time.monotonic() + timeout
    while True:
        try:
            result = probe()
            if result:
                return result
        except (sp.CalledProcessError, sp.TimeoutExpired) as exc:
            if time.monotonic() >= until:
                raise RuntimeError(f"{label} 超时") from exc
        require(time.monotonic() < until, f"{label} 超时")
        time.sleep(4)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


SEALOS_NAME = r"sealos_([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?)_linux_amd64\.tar\.gz"


def sealos_entry(manifest):
    """Read a single, exact client pin from an already trusted manifest."""
    lines = [s for s in manifest.splitlines() if "offline-bundle/bin/sealos_" in s]
    require(len(lines) == 1, "离线清单必须包含且仅包含一个 Sealos Linux amd64 客户端")
    match = re.fullmatch(r"([0-9a-f]{64})  (offline-bundle/bin/" + SEALOS_NAME + ")", lines[0])
    require(match, "Sealos 归档名称或 SHA256 格式错误")
    return match.groups()  # SHA256, path relative to base, version


def sealos_version(base=None):
    """Resolve at run time, including when the launcher lives outside the extracted kit."""
    return sealos_entry(trusted_manifest((base or BASE) / "SHA256SUMS"))[2]


def check_sealos_cli(output, base=None):
    expected = sealos_version(base)
    # Other sections (e.g. kubernetes) can also have a gitVersion field.
    values = []
    inside = False
    for line in output.splitlines():
        if line and not line[0].isspace():
            inside = line.rstrip() == "SealosVersion:"
        elif inside and line.strip().startswith("gitVersion:"):
            values.append(line.split(":", 1)[1].strip().removeprefix("v"))
    require(values == [expected], f"Sealos CLI 版本不匹配，需要 {expected}，请核对离线包和已安装版本")
    return expected


def trusted_manifest(manifest):
    pins = EMBEDDED["base.pins"].splitlines() if EMBEDDED is not None else [MANIFEST]
    require(not manifest.is_symlink() and manifest.is_file(), "缺少常规文件 SHA256SUMS")
    text = manifest.read_bytes()
    if hashlib.sha256(text).hexdigest() not in pins:
        import official
        selection = official.selected(manifest.parent)
        require(selection and text == official.manifest(selection).encode("ascii"),
                "离线包清单不匹配，请使用同一构建的完整包和入口")
    return text.decode("ascii")


def sealos_binary_sha(check_version=False, base=None):
    """Compute reset ownership from the trusted package, never from the installed CLI."""
    base = base or BASE
    sha, name, version = sealos_entry(trusted_manifest(base / "SHA256SUMS"))
    path = base / name
    require(path.resolve() == base.resolve() / name
            and path.is_file() and digest(path) == sha, "Sealos 版本或归档摘要错误")
    with tarfile.open(path, "r:gz") as tar:
        entries = [m for m in tar if m.name == "sealos"]
        require(len(entries) == 1 and entries[0].isfile() and entries[0].mode & 0o111
                and not entries[0].mode & 0o6000, "Sealos CLI 归档文件异常")
        with tar.extractfile(entries[0]) as src, tempfile.TemporaryDirectory() as folder:
            cli = Path(folder) / "sealos"
            with cli.open("xb") as out:
                shutil.copyfileobj(src, out)
            if check_version:
                cli.chmod(0o700)
                # Even "version" creates $HOME/.sealos/logs in Sealos 5.1.1.
                # Confine both probes to the temporary extraction directory.
                env = dict(os.environ, HOME=folder)
                check_sealos_cli(read(cli, "version", timeout=30, env=env), base)
                if shutil.which("sealos"):
                    check_sealos_cli(read("sealos", "version", timeout=30, env=env), base)
                    require(digest(Path(shutil.which("sealos"))) == digest(cli),
                            "现有 Sealos 与选定程序摘要不符，请先核实并移走冲突的 CLI")
                print("已核对 Sealos CLI", version, "与离线清单一致", flush=True)
            return digest(cli)


def verify_files(folder, host=False):
    manifest = folder / "SHA256SUMS"
    if folder.is_symlink():
        require(not host and folder.resolve() == Path("/opt/sealos-k8s-offline"),
                "只允许指向原始 /opt/sealos-k8s-offline 目录")
    require(not manifest.is_symlink(), "清单不能为符号链接")
    content = manifest.read_text() if host else trusted_manifest(manifest)
    names = []
    for line in content.splitlines():
        match = re.fullmatch(r"([a-f0-9]{64})  ([A-Za-z0-9_./%+~-]+)", line)
        require(match, f"清单格式错误 {manifest}")
        sha, name = match.groups()
        path = folder / name
        require(not Path(name).is_absolute() and ".." not in Path(name).parts and
                name == str(Path(name)) and name not in names and
                path.resolve() == folder.resolve() / name and path.is_file(),
                f"无效文件 {name}")
        if host:
            require(name == "HOST-OS.txt" or
                    re.fullmatch(r"packages/[\w.%+~-]+\.(deb|rpm)", name),
                    f"不支持的系统包 {name}")
        require(digest(path) == sha, f"摘要不匹配 {name}")
        names.append(name)
    if host:
        listed = {"packages/" + f.name for f in (folder / "packages").iterdir()}
        require(listed and listed | {"HOST-OS.txt"} == set(names), "系统包文件与清单不一致")
    return names


def files_to_send():
    require(not ENTRY or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\.py", ENTRY.name),
            "请将单文件入口保存为 k8s.py 再执行")
    require((BASE / "SHA256SUMS").is_file() and (DEPS / "SHA256SUMS").is_file(),
            "缺少离线制品。新机使用 install --offline-dir，已有集群请从正式任务的 sealos-kit/k8s.py 或旧完整目录运行")
    names = [ENTRY.name if ENTRY else "scripts/offline.py"]
    if (KIT / "official.lock").exists():
        import official
        official.selected(BASE)
        names.append(official.LOCK)
    for folder in (BASE, DEPS):
        for name in verify_files(folder, host=folder == DEPS) + ["SHA256SUMS"]:
            names.append(str((folder / name).relative_to(KIT)))
    return names


def linux():
    require(platform.system() == "Linux" and platform.machine() == "x86_64"
            and os.geteuid() == 0, "请在 Linux x86_64 主机以 root 执行")
    os.environ.update(HOME="/root", NO_COLOR="1", LC_ALL="C",
                      PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                      KUBECONFIG="/etc/kubernetes/admin.conf")
    for key in ("CHECK_HOST_LIB_ONLY", "SEALOS_K8S_STATE_DIR", "BASH_ENV",
                "HELM_KUBECONTEXT", "HELM_KUBEAPISERVER", "HELM_KUBETOKEN"):
        os.environ.pop(key, None)


def ipv4(value):
    ip = ipaddress.IPv4Address(value)
    require(any(ip in ipaddress.ip_network(net) for net in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
            and ip not in ipaddress.ip_network("10.96.0.0/22"),
            f"需要与集群网段不重叠的私网 IPv4 地址 {value}")
    return str(ip)


def identity(ip):
    ipv4(ip)
    local = read("ip", "-4", "-o", "address", "show", "scope", "global")
    require(re.search(r"\binet " + re.escape(ip) + r"/", local), f"本机未配置 {ip}")
    name = socket.gethostname().lower()
    mid = Path("/etc/machine-id").read_text().strip()
    require(re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", name)
            and re.fullmatch("[0-9a-f]{32}", mid), "无效的 hostname 或 machine-id")
    return {"ip": ip, "name": name, "machine": mid}


def clean_host():
    for name in ("/etc/kubernetes", "/var/lib/kubelet", "/etc/cni/net.d", "/var/lib/etcd",
                 "/var/lib/containerd", "/var/lib/sealos", "/root/.sealos",
                 "/root/.kube/config", "/run/containerd/containerd.sock", STATE):
        p = Path(name)
        require(not p.is_symlink() and (not p.exists() or
                (p.is_dir() and not any(p.iterdir()))), f"检测到已有状态 {p}，禁止覆盖")
    for cmd in ("containerd", "kubelet"):
        require(not shutil.which(cmd), f"检测到已有 {cmd}")
    require(len(Path("/proc/swaps").read_text().splitlines()) <= 1, "请先关闭 swap")
    require(not SYSCTL.is_symlink() and (not SYSCTL.exists() or
            SYSCTL.read_text() == FORWARD), f"已有不同配置 {SYSCTL}")
    for cmd in ("ssh", "ssh-keygen", "ip", "ss", "modprobe", "iptables", "sysctl",
                "bash", "systemctl", "tar", "openssl", "sha256sum", "curl"):
        require(shutil.which(cmd), f"基础系统缺少 {cmd}")
    links = read("ip", "-o", "link", "show")
    require(not re.search(r": (cilium_host|cilium_net|kube-ipvs0)[:@]", links), "残留集群网卡")
    for args in (["iptables-save"], ["nft", "list", "ruleset"]):
        if shutil.which(args[0]):
            require(not re.search("KUBE-|CILIUM_", read(*args)), "检测到集群网络规则")


def host_check(ip, final=False):
    run("bash", CHECK, "check", "--master-ip", ip, "--sealos-version", sealos_version(),
        "--ssh-user", "root", "--ssh-port", "22", "--ssh-auth", "key",
        "--cni", "cilium", "--ingress-hostnetwork", *(["--check-nfs"] if final else []))


APT_OFFLINE = ("-o", "Dir::Etc::sourcelist=/dev/null", "-o", "Dir::Etc::sourceparts=-",
               "--no-download", "--no-remove", "--no-install-recommends")


def deb_preview(debs):
    """Report APT's actual transaction, including transitive dependencies, without installing."""
    try:
        preview = read("apt-get", *APT_OFFLINE, "-s", "install", *debs,
                       env={**os.environ, "LC_ALL": "C"})
    except sp.CalledProcessError as exc:
        print(exc.stdout or "", flush=True)
        raise
    print(preview, flush=True)
    pending = re.findall(r"^Inst ([a-z0-9.+:-]+) ", preview, re.M)
    print("离线依赖待处理 DEB", ", ".join(pending) or "无", flush=True)
    return pending


def client_libraries():
    # The optional pool is not in the bootstrap files transferred to Workers.
    if ENTRY and (KIT / "tools/ubuntu-nfs").is_dir():
        import ubuntu_nfs
        return ubuntu_nfs.libraries(KIT, ubuntu_nfs.installed(), client=True)
    return []


def preflight(ip, master=None, *, fresh=False, repair=False):
    who = identity(ip)
    clean_host()
    if not master:
        sealos_binary_sha(check_version=True)
    host_check(ip)
    if master:
        resolver()
        require(not os.path.lexists(DNS_DROPIN), "已存在同名 kubelet DNS 配置，停止扩容")
        # The API server and registry do not exist until after initial install.
        for port in ((22,) if fresh else (6443, 5000)):
            with socket.create_connection((ipv4(master), port), timeout=6):
                print(f"已连接首台控制面 {master}:{port}")
    run("bash", BASE / "install-host-packages-offline.sh", "--check", DEPS)
    debs = sorted((DEPS / "packages").glob("*.deb"))
    if debs:
        deb_preview(debs + client_libraries())
    else:
        try:
            rpm_packages(test=True)
        except MissingRockyKey:
            if not (master and fresh and repair):
                raise
            from rocky import repair_key
            repair_key()
            # The system trust store must now pass the original verification
            # and the complete offline DNF test, without any bypass flags.
            rpm_packages(test=True)
            print("Rocky 9 官方公钥已修复，系统验签和 DNF 事务模拟通过", flush=True)
    return who


class MissingRockyKey(RuntimeError):
    """The only signature failure eligible for unattended fresh-host repair."""


def verify_rpm_signature(path):
    try:
        sig = read("rpmkeys", "--checksig", path, env={**os.environ, "LC_ALL": "C"})
    except sp.CalledProcessError:
        sig = ""
    if sig.endswith("digests signatures OK"):
        return
    # The short report combines NOKEY, BAD and unsigned packages. Only offer
    # vendor trust setup for an intact package with the expected signing key.
    check = sp.run(["rpmkeys", "--checksig", "--verbose", path], text=True,
                   env={**os.environ, "LC_ALL": "C"}, stdout=sp.PIPE, stderr=sp.STDOUT)
    details = check.stdout or ""
    key = "/etc/pki/rpm-gpg/RPM-GPG-KEY-Rocky-9"
    if (re.search(r"key ID (?:702d426d)?350d275d:\s*NOKEY\b", details, re.I)
            and not re.search(r"\b(?:BAD|FAILED|NOT OK|NOTTRUSTED)\b", details, re.I)
            and (DEPS / "HOST-OS.txt").read_text().splitlines()[:2] == ["rocky", "9.0"]):
        raise MissingRockyKey(
            f"RPM 签名校验失败 {path.name}，NOKEY 350d275d。请在目标机执行 rpm -V rocky-gpg-keys "
            f"和 gpg --show-keys --with-fingerprint {key}，对照 https://rockylinux.org/resources/gpg-key-info "
            "核对完整指纹 21CB256AE16FC54C6E652949702D426D350D275D。仅当文件完整、指纹一致且获准修改信任库时，"
            f"执行 rpmkeys --import {key}，再运行原预检。脚本未导入密钥。")
    raise RuntimeError(f"RPM 缺少可信签名或文件损坏 {path.name}。请执行 rpmkeys --checksig --verbose "
                       f"{path}，核对来源、发行版、SHA256 与签名并更换异常文件，禁止跳过验签。")


RPM_SPEC = "%{NAME} %{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}"


def rpm_inventory(*options):
    return set(read("rpm", *options, "-qa", "--qf", RPM_SPEC + "\\n").splitlines())


def rpm_pending(packages, verify, *, installed=None, query_db=None):
    if installed is None:
        installed = rpm_inventory()
    names = {s.split()[0] for s in installed}
    options = ["--dbpath", query_db] if query_db else []
    new = []
    for path in packages:
        verify(path)
        spec = read("rpm", *options, "-qp", "--qf", RPM_SPEC, path)
        if spec not in installed:
            require(spec.split()[0] not in names, f"拒绝替换现有系统包，请匹配目标镜像 {spec}")
            new.append(path)
    return new


def rpm_packages(test):
    verify_files(DEPS, host=True)
    packages = sorted((DEPS / "packages").glob("*.rpm"))
    require(packages and shutil.which("rpmkeys") and shutil.which("dnf"), "缺少 RPM 或 DNF 工具")
    new = rpm_pending(packages, verify_rpm_signature)
    print("RPM 签名已核对", len(packages), "待安装", len(new), flush=True)
    if test:
        print("离线依赖待处理 RPM", ", ".join(p.name for p in new) or "无", flush=True)
    if new:
        cmd = ["dnf", "--noplugins", "--disablerepo=*", "--setopt=install_weak_deps=False",
               "--setopt=localpkg_gpgcheck=True", "-y"]
        if test:
            cmd.append("--setopt=tsflags=test")
        run(*cmd, "install", *new)


@contextmanager
def deb_cache(debs):
    # Jammy's APT --no-download skips even the file transport. Supply the
    # verified archives in a private cache, using the version *with* its epoch.
    with tempfile.TemporaryDirectory(dir="/var/tmp", prefix="sealos-apt.") as tmp:
        cache = Path(tmp) / "archives"
        (cache / "partial").mkdir(parents=True)
        for deb in debs:
            name = read("dpkg-deb", "--show", "--showformat=${Package}_${Version}_${Architecture}", deb)
            require(re.fullmatch(r"[a-z0-9.+-]+_[A-Za-z0-9.+:~-]+_[a-z0-9-]+", name),
                    f"DEB 元数据异常 {deb.name}")
            dest = cache / (name.replace(":", "%3a") + ".deb")
            require(not dest.exists(), f"重复的 DEB 制品 {dest.name}")
            shutil.copyfile(deb, dest)
        config = Path(tmp) / "apt.conf"
        config.write_text(f'Dir::Cache::archives "{cache}/";\n')
        yield {**os.environ, "APT_CONFIG": str(config), "DEBIAN_FRONTEND": "noninteractive",
               "NEEDRESTART_MODE": "l"}


def install_host_packages():
    cmd = ("bash", BASE / "install-host-packages-offline.sh", "--install", DEPS)
    debs = sorted((DEPS / "packages").glob("*.deb"))
    if not debs:
        rpm_packages(test=False)
        return
    verify_files(DEPS, host=True)
    extra = client_libraries()
    if extra:
        deb_preview(debs + extra)
        cmd = ("apt-get", *APT_OFFLINE, "-y", "install", *debs, *extra)
    with deb_cache(debs + extra) as env:
        run(*cmd, env=env)


@contextmanager
def reserve_bootstrap_ports():
    # Sealos widens the ephemeral port range to 1024-65535 before kubeadm
    # binds its listeners. Keep local registry connections off those ports.
    path = Path("/proc/sys/net/ipv4/ip_local_reserved_ports")
    before = path.read_text().strip()
    ports = "2379-2380,5000,5050,6443,10248-10250,10256-10259"
    path.write_text(",".join(filter(None, [before, ports])) + "\n")
    active = path.read_text().strip()
    print("初始化期间保留端口", active, flush=True)
    try:
        yield
    finally:
        if path.read_text().strip() == active:
            path.write_text(before + "\n")
            require(path.read_text().strip() == before, "临时端口保留设置恢复失败")
            print("已恢复主机原有端口保留设置", flush=True)
        else:
            print("主机端口保留设置已被其他进程修改，请核对 ip_local_reserved_ports", file=sys.stderr)


def prepare(ip):
    install_host_packages()
    for cmd in ("mount.nfs", "conntrack", "socat"):
        require(shutil.which(cmd), f"系统离线依赖不完整，缺少 {cmd}")
    if not SYSCTL.exists():
        with SYSCTL.open("x") as f:
            f.write(FORWARD)
    run("sysctl", "-p", SYSCTL)
    require(read("sysctl", "-n", "net.ipv4.ip_forward") == "1", "IPv4 转发未启用")
    host_check(ip, final=True)


def bootstrap_yaml(text):
    cert_paths = re.findall(r"^(?:tlsCertFile|tlsPrivateKeyFile):(.*)$", text, re.M)
    require(len(re.findall(r"^kind: KubeletConfiguration$", text, re.M)) == 1 and
            all(p.strip() in ("", '""', "''") for p in cert_paths),
            "非标准 kubelet 配置或存在自定义证书")
    field = "serverTLSBootstrap: true"
    if re.search("^serverTLSBootstrap:", text, re.M):
        require(len(re.findall("^serverTLSBootstrap:", text, re.M)) == 1 and
                re.search(r"^serverTLSBootstrap: (true|false)$", text, re.M),
                "无法解析 serverTLSBootstrap")
        return re.sub("^serverTLSBootstrap: .*?$", field, text, flags=re.M)
    return text.rstrip() + "\n" + field + "\n"


def resolver(paths=("/run/systemd/resolve/resolv.conf", "/etc/resolv.conf")):
    for name in paths:
        path = Path(name)
        if not path.is_file():
            continue
        servers = re.findall(r"^\s*nameserver\s+(\S+)", path.read_text(), re.M)
        if servers and all(not ipaddress.ip_address(s).is_loopback for s in servers):
            return name
    raise RuntimeError("缺少可供 Pod 使用的非回环 DNS 解析器")


def node_config(text, path):
    text = bootstrap_yaml(text)
    fields = re.findall(r"^resolvConf:(.*)$", text, re.M)
    require(len(fields) <= 1, "重复的 resolvConf")
    if not fields:
        return text.rstrip() + "\nresolvConf: " + path + "\n"
    old = fields[0].strip().strip("'\"")
    require(old in ("/etc/resolv.conf", "/run/systemd/resolve/resolv.conf"),
            "拒绝覆盖自定义 kubelet DNS 路径")
    return re.sub(r"^resolvConf:.*$", "resolvConf: " + path, text, flags=re.M)


DNS_DROPIN = Path("/run/systemd/system/kubelet.service.d/91-sealos-bootstrap-dns.conf")
DNS_OVERRIDE = ('Environment="KUBELET_CONFIG_ARGS=--config=/var/lib/kubelet/config.yaml '
                '--resolv-conf=/etc/resolv.conf"\n')


def join_hostname(who, enable, hosts=Path("/etc/hosts")):
    """Go/kubeadm can bypass NSS myhostname. Use only this join's exact local row."""
    require(re.fullmatch(r"/var/tmp/sealos-join\.[a-zA-Z0-9]{10}", str(KIT)),
            "名称解析临时记录必须与当前扩容任务绑定")
    ip, name = ipv4(who["ip"]), who["name"]
    require(re.fullmatch(r"[a-z0-9][a-z0-9.-]*", name), "异常本机主机名")
    require(hosts.resolve() == hosts and hosts.is_file() and hosts.stat().st_uid == os.geteuid()
            and hosts.stat().st_nlink == 1 and not hosts.stat().st_mode & 0o022, "本机 hosts 路径或权限异常")
    marker = "# " + KIT.name
    row = f"{ip} {name} {marker}\n"
    with hosts.open("rb") as src:
        fcntl.flock(src, fcntl.LOCK_EX)
        original = src.read()
        lines = original.decode().splitlines(keepends=True)
        if enable:
            require(not any("# sealos-join." in line for line in lines),
                    "存在上次扩容的临时主机名记录，请先核查")
            if any(name in line.partition("#")[0].lower().split()[1:] for line in lines):
                return  # Do not shadow an operator-managed name.
            require(not original or original.endswith(b"\n"), "请先在 /etc/hosts 末行补换行")
            updated = original + row.encode()
        else:
            if not any(marker in line for line in lines):
                return
            require(lines.count(row) == 1 and sum(marker in line for line in lines) == 1,
                    "本次临时主机名记录已变化，拒绝覆盖")
            updated = "".join(line for line in lines if line != row).encode()
        with tempfile.NamedTemporaryFile(dir=hosts.parent, delete=False) as dst:
            tmp = Path(dst.name)
        try:
            tmp.write_bytes(updated)
            os.chown(tmp, hosts.stat().st_uid, hosts.stat().st_gid)
            shutil.copystat(hosts, tmp)
            if "security.selinux" in os.listxattr(hosts):
                require(os.getxattr(hosts, "security.selinux") == os.getxattr(tmp, "security.selinux"),
                        "拒绝修改 hosts SELinux 标签")
            require(os.path.samestat(os.fstat(src.fileno()), hosts.stat()) and hosts.read_bytes() == original,
                    "hosts 在扩容期间发生并发修改")
            os.replace(tmp, hosts)
        finally:
            tmp.unlink(missing_ok=True)
    print("已暂存离线主机名" if enable else "已回收离线主机名", ip, name, flush=True)


def join_override(stage, local_dns):
    require(re.fullmatch(r"/var/tmp/sealos-join\.[a-zA-Z0-9]{10}", str(stage)),
            "kubelet 等待路径必须属于本次扩容")
    # containerd starts before kubeadm. Gate only the new kubelet and never
    # let it create DaemonSet pods before the local, verified images exist.
    unit = ("[Service]\nTimeoutStartSec=180s\n"
            f"ExecStartPre=/bin/sh -ec 'until test -f {stage}/images.ready; do sleep 1; done'\n")
    return unit + (DNS_OVERRIDE if local_dns else "")


def bootstrap_dns(enable):
    """Gate first startup, and override the resolver on non-resolved hosts."""
    path = DNS_DROPIN
    require(path.resolve() == path and not path.is_symlink(), "拒绝修改链接 DNS 配置")
    if enable:
        local_dns = resolver() == "/etc/resolv.conf"
        require(not os.path.lexists(KIT / "images.ready"), "扩容目录已有镜像完成标记")
        content = join_override(KIT, local_dns)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x") as f:
            f.write(content)
        print("已设置 kubelet 首次启动等待离线镜像校验")
        if local_dns:
            print("已在 kubelet 首次启动前设置本机 /etc/resolv.conf")
    elif path.exists():
        require(path.is_file() and path.stat().st_uid == 0
                and path.read_text() in (join_override(KIT, False), join_override(KIT, True)),
                "临时 kubelet DNS 配置已变化")
        path.unlink()
        print("已移除启动时的临时 DNS 和镜像等待配置")
    else:
        return
    run("systemctl", "daemon-reload")


def local_tls(adapt_dns=False):
    cfg = Path("/var/lib/kubelet/config.yaml")
    require(cfg.is_file() and not cfg.is_symlink(), "找不到标准 kubelet 配置")
    old = cfg.read_text()
    new = node_config(old, resolver()) if adapt_dns else bootstrap_yaml(old)
    if adapt_dns:
        print("目标 kubelet", next(x for x in new.splitlines() if x.startswith("resolvConf:")))
    if old != new:
        backup = cfg.with_name("config.before-sealos-" + digest(cfg)[:16] + ".yaml")
        if not backup.exists():
            with backup.open("x") as dst:
                backup.chmod(0o600)
                dst.write(old)
        require(not backup.is_symlink() and backup.read_text() == old, "kubelet 配置备份异常")
        print("已备份 kubelet 配置", backup)
        with tempfile.NamedTemporaryFile(mode="w", dir=cfg.parent, delete=False) as dst:
            dst.write(new)
        os.replace(dst.name, cfg)
        run("systemctl", "restart", "kubelet")


def image_refs(digests=False):
    # A standalone setup-nfs/verify entry may not have a staged kit beside it.
    # Use the same pinned checker as the builder, never unverified adjacent code.
    checker = resource("check-single-node-host.sh") if EMBEDDED is not None else CHECK.read_text()
    images = checker.split("<<'EXPECTED_IMAGES'\n", 1)[1].split("\nEXPECTED_IMAGES")[0]
    refs = {ref.split("@")[0] for ref in images.splitlines()}
    require(len(refs) == 12, "离线镜像清单异常")
    if digests:
        pinned = set()
        for image in images.splitlines():
            tag, _, sha = image.partition("@")
            if sha:
                require(re.fullmatch("sha256:[0-9a-f]{64}", sha), f"镜像摘要异常 {image}")
                pinned.add(tag.rsplit(":", 1)[0] + "@" + sha)
        require(len(pinned) == 3 and {p.split("@")[0] for p in pinned} == set(CILIUM_REPOS.values()),
                "Cilium 镜像摘要清单异常")
        return pinned
    return refs


def check_images():
    actual = set(read("ctr", "-n", "k8s.io", "images", "list", "-q").splitlines())
    missing = (image_refs() | image_refs(digests=True)) - actual
    require(not missing, f"containerd 缺少 {sorted(missing)}")
    print("containerd/k8s.io 已核对 12 个插件镜像标签和 3 个 Cilium 摘要引用")


def import_cilium():
    # The pinned v1 installer imports tags only. Kubelet resolves tag@digest
    # by repo@digest, and ctr --digests alone uses an import-<date> repository.
    for name, repo in CILIUM_REPOS.items():
        run("ctr", "-n", "k8s.io", "images", "import", "--base-name", repo, "--digests",
            BUNDLE / "images" / (name + ".tar"), stdout=sp.DEVNULL, timeout=300)
    def cri_has(ref):
        info = json.loads(read("crictl", "inspecti", ref, timeout=10))
        return ref in (info["status"].get("repoDigests") or [])

    for ref in sorted(image_refs(digests=True)):
        wait_for(ref, lambda: cri_has(ref), 45)
        print("CRI 已核对", ref, flush=True)


def import_images():
    def ready():
        if not (shutil.which("ctr") and shutil.which("crictl") and
                Path("/run/containerd/containerd.sock").is_socket()):
            return False
        version = read("ctr", "-n", "k8s.io", "version", timeout=10, stderr=sp.DEVNULL)
        return "Server:" in version and read("crictl", "version", timeout=10, stderr=sp.DEVNULL)

    wait_for("containerd 和 CRI", ready, 900)
    import_cilium()
    for name in IMAGES:
        run("ctr", "-n", "k8s.io", "images", "import", BUNDLE / "images" / (name + ".tar"),
            stdout=sp.DEVNULL, timeout=300)
    check_images()


def drop_admin_copy(expected, check_only=False):
    cfg = Path("/root/.kube/config")
    require(cfg.resolve() == cfg, "拒绝修改链接 kubeconfig")
    if cfg.exists():
        require(cfg.is_file() and digest(cfg) == expected, "发现不同的 kubeconfig，保留并停止")
        if not check_only:
            cfg.unlink()
            print("已清除 Sealos 自动写入的同摘要管理员配置副本")


def fresh_identity(ip):
    who = identity(ip)
    clean_host()
    require(not shutil.which("sealos"), "已有 Sealos，请确认是否为专用空机，禁止覆盖")
    for path in (KEY, KEY.with_suffix(".pub"), Path("/var/lib/sealos-k8s-reset/pending.json")):
        require(not os.path.lexists(path), f"已有部署密钥或未完成操作 {path}，请核对主机")
    for path in (KEY.parent, KEY.parent / "authorized_keys", KEY.parent / "known_hosts"):
        if os.path.lexists(path):
            require(path.resolve() == path and path.stat().st_uid == 0 and not path.stat().st_mode & 0o022
                    and (path.is_dir() if path == KEY.parent else path.is_file()),
                    f"请修复 SSH 文件路径、属主或权限 {path}")
    require(shutil.disk_usage("/var/lib").free >= 10 * 1024**3,
            "新机 /var/lib 空间不足，请扩容至至少 10 GiB")
    return who


def remote_main():
    parser = argparse.ArgumentParser(description="内部节点操作，由首个 Master 调用")
    parser.add_argument("action", choices=["check", "prepare", "images", "tls", "dns-start", "dns-stop", "hosts-stop",
                                           "fresh-id", "fresh-check", "fresh-repair", "live-deps"])
    parser.add_argument("ip", type=ipv4)
    parser.add_argument("master", type=ipv4)
    parser.add_argument("machine", nargs="?")
    parser.add_argument("--worker-admin-sha")
    args = parser.parse_args()
    linux()
    who = identity(args.ip)
    if args.action == "fresh-id":
        require((KEY.parent / "authorized_keys").is_file(), "缺少 Worker 初始授权文件，请核对 root 公钥登录")
        print(json.dumps(fresh_identity(args.ip)))
        return
    if args.action != "check":
        require(args.machine == who["machine"], "远端机器标识变化")
    if args.action == "live-deps":
        verify_files(DEPS, host=True)
        target = read("sh", "-ec", '. /etc/os-release; printf "%s\\n" "$ID" "$VERSION_ID" "$(uname -m)"')
        require(target == (DEPS / "HOST-OS.txt").read_text().strip(), "Worker 系统与离线依赖不匹配")
        if target.startswith("rocky\n"):
            rpm_packages(test=True)
        else:
            packages = sorted((DEPS / "packages").glob("*.deb"))
            require(packages and target.startswith("ubuntu\n"), "未找到 Ubuntu 依赖")
            deb_preview(packages)
        print("Worker 在线节点离线依赖预演通过")
    elif args.action in ("fresh-check", "fresh-repair"):
        fresh_identity(args.ip)
        files_to_send()
        preflight(args.ip, args.master, fresh=True, repair=args.action == "fresh-repair")
        print("Worker 空机离线依赖检查通过")
    elif args.action in ("check", "prepare"):
        files_to_send()
        preflight(args.ip, args.master)
        if args.action == "prepare":
            prepare(args.ip)
        print(json.dumps(who))
    elif args.action in ("dns-start", "dns-stop"):
        bootstrap_dns(args.action == "dns-start")
        join_hostname(who, args.action == "dns-start")
    elif args.action == "hosts-stop":
        join_hostname(who, False)
    elif args.action == "images":
        verify_files(BASE)
        try:
            import_images()
            (KIT / "images.ready").touch(mode=0o600)
            print("离线镜像已核验，允许 kubelet 启动", flush=True)
        except OSError as exc:
            if exc.errno != errno.ETXTBSY:
                raise
            print("运行时工具持续写入，待 Sealos 完成后重试", file=sys.stderr)
            sys.exit(75)
    else:
        if args.worker_admin_sha:
            drop_admin_copy(args.worker_admin_sha)
        local_tls(adapt_dns=True)
        for service in ("kubelet", "containerd", "image-cri-shim"):
            run("systemctl", "is-active", "--quiet", service)
            run("systemctl", "is-enabled", "--quiet", service)
        require(read("sysctl", "-n", "net.ipv4.ip_forward") == "1", "转发配置异常")


if __name__ == "__main__":
    try:
        remote_main()
    except (OSError, RuntimeError, ValueError, sp.SubprocessError) as exc:
        sys.exit(f"新节点操作失败 {exc}")
