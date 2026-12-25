"""Use vendor media without rebuilding the installer or changing the supplied archives."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tarfile
import tempfile

import offline as host
from offline import digest, require

ADDONS = "sealos-addons-amd64.tar"
FULL = "sealos-kit-amd64.tar"
BASE = "sealos-k8s-offline"
LOCK = "official.lock"
CHECKER = "check-single-node-host.sh"
HEX = r"[a-f0-9]{64}"
VERSION = r"(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})"
IMAGE = r"(?:[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/)*labring/kubernetes:v(" + VERSION + ")"
OCI_HELP = "请用 sealos save -o kubernetes.tar 导出单个 linux/amd64 的 labring/kubernetes（containerd）OCI 集群镜像"
MEDIA_HELP = f"请补齐配套的 {ADDONS}，也可放入 v1.6.0 的 {FULL} 复用组件"


def addons():
    return {name: sha for sha, name in
            (line.split("  ") for line in host.resource("addons.lock").splitlines())}


def compatibility(cli, ref):
    match = re.fullmatch(IMAGE, ref)
    require(match, "镜像引用或标签无效，" + OCI_HELP)
    require(re.fullmatch(VERSION, cli) and (5, 1, 0) <= tuple(map(int, cli.split("."))) < (6, 0, 0),
            f"Sealos {cli} 超出当前 CLI 兼容范围，请使用 5.1.0 及以上的 5.x 稳定版")
    version = match[1]
    require((1, 32) <= tuple(map(int, version.split(".")[:2])) <= (1, 35),
            f"Kubernetes v{version} 超出配套 Cilium 和 Ingress 范围，请选用 1.32 至 1.35 稳定版")
    return "v" + version


def manifest(selection):
    """Only two payload hashes can vary. Never accept a manifest or a checker from the input."""
    require(isinstance(selection, dict) and set(selection) == {"cli", "cli_sha", "ref", "image_sha"}
            and all(isinstance(v, str) for v in selection.values())
            and all(re.fullmatch(HEX, selection[k]) for k in ("cli_sha", "image_sha")),
            "官方包版本记录损坏，请恢复原任务目录")
    cli = selection["cli"]
    kube = compatibility(cli, selection["ref"])
    files = {n[len(BASE)+1:]: sha for n, sha in addons().items() if n.startswith(BASE + "/")}
    files[CHECKER] = hashlib.sha256(host.resource(CHECKER).encode()).hexdigest()
    files[f"offline-bundle/bin/sealos_{cli}_linux_amd64.tar.gz"] = selection["cli_sha"]
    files[f"offline-bundle/images/kubernetes-{kube}.tar"] = selection["image_sha"]
    return "".join(f"{sha}  {n}\n" for n, sha in sorted(files.items()))


def selected(base):
    """A private per-run selection, also transferred over pinned SSH to the temporary Worker."""
    kit = base.parent
    lock = kit / LOCK
    if not os.path.lexists(lock):
        return None
    require(base.name == BASE and kit.resolve() == kit and lock.is_file() and lock.stat().st_size <= 2048
            and all(not p.is_symlink() and p.stat().st_uid == os.geteuid() and not p.stat().st_mode & 0o077
                    for p in (kit, lock)), "版本记录或任务目录不安全，请使用原始私有任务目录")
    selection = json.loads(lock.read_text("ascii"))
    expected = manifest(selection)
    path = base / "SHA256SUMS"
    require(path.is_file() and not path.is_symlink() and path.read_bytes() == expected.encode("ascii"),
            "官方包工作清单已变化，请恢复可信任务目录")
    return selection


def entries(tar):
    items = {}
    for item in tar:
        name = item.name
        require(len(items) < 2048 and name and str(Path(name)) == name and not Path(name).is_absolute()
                and ".." not in Path(name).parts and name not in items and not item.issparse()
                and (item.isdir() or item.isfile()), "归档有链接、重复条目或危险路径，请重新取得正规离线包")
        items[name] = item
    return items


def cli_archive(path):
    with tarfile.open(path, "r:gz") as tar:
        item = entries(tar).get("sealos")
        require(item and item.isfile() and item.mode & 0o111 and not item.mode & 0o6000
                and 64 <= item.size <= 512 * 1024**2, "归档缺少可执行的 sealos，请使用官方 Linux amd64 tar.gz")
        with tar.extractfile(item) as binary:
            header = binary.read(20)
            require(header.startswith(b"\x7fELF\x02\x01") and header[18:20] == b"\x3e\x00",
                    "Sealos CLI 架构不符，请更换 linux_amd64 安装包")


def image_archive(path):
    """Validate descriptors and payloads without extracting any layer to the filesystem."""
    with tarfile.open(path, "r:") as tar:
        items = entries(tar)

        def document(name):
            item = items.get(name)
            require(item and item.isfile() and 0 < item.size <= 2**20, f"镜像缺少有效的 {name}，" + OCI_HELP)
            with tar.extractfile(item) as src:
                return json.load(src)

        def verify(desc):
            sha = desc["digest"]
            require(re.fullmatch("sha256:" + HEX, sha), "镜像描述符摘要错误，" + OCI_HELP)
            name = "blobs/sha256/" + sha[7:]
            item = items.get(name)
            require(item and item.isfile() and item.size == desc["size"] and item.size > 0,
                    "镜像层缺失或长度异常，" + OCI_HELP)
            with tar.extractfile(item) as src:
                check = hashlib.sha256()
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    check.update(chunk)
            require(check.hexdigest() == sha[7:], "OCI 内部 SHA256 不匹配，" + OCI_HELP)
            return name

        index = document("index.json")
        require(document("oci-layout")["imageLayoutVersion"] == "1.0.0" and index["schemaVersion"] == 2
                and len(index["manifests"]) == 1, "OCI 布局错误或包含多个镜像，" + OCI_HELP)
        desc = index["manifests"][0]
        ref = desc["annotations"]["org.opencontainers.image.ref.name"]
        require(re.fullmatch(IMAGE, ref), "不是带稳定版本的 Kubernetes 集群镜像，" + OCI_HELP)
        data = document(verify(desc))
        require(data["schemaVersion"] == 2 and data["layers"], "缺少集群镜像层，" + OCI_HELP)
        config = document(verify(data["config"]))
        require(config["os"] == "linux" and config["architecture"] == "amd64",
                "集群镜像架构错误，" + OCI_HELP)
        settings = config["config"]
        labels = settings["Labels"]
        require(labels.get("sealos.io.type") == "rootfs" and labels.get("sealos.io.version") == "v1beta1"
                and labels.get("version") == ref.rsplit(":", 1)[1],
                "ClusterImage rootfs 类型、规范或内部版本与标签不符，" + OCI_HELP)
        env = dict(s.split("=", 1) for s in settings.get("Env", []) if "=" in s)
        require(env.get("SEALOS_SYS_CRI_ENDPOINT", "").endswith("/containerd/containerd.sock")
                and env.get("registryDomain") == "sealos.hub" and env.get("registryPort") == "5000",
                "运行时或离线仓库不兼容，请选择使用 containerd 和 sealos.hub:5000 的集群镜像")
        for layer in data["layers"]:
            verify(layer)
        return ref


def checksum(path, explicit=None, pinned_members=False):
    sidecar = Path(str(path) + ".sha256")
    if os.path.lexists(sidecar):
        require(sidecar.is_file() and not sidecar.is_symlink() and sidecar.stat().st_size <= 1024,
                f"{sidecar.name} 异常，请重新复制校验文件")
        parts = sidecar.read_text("ascii").split()
        require(len(parts) in (1, 2) and (len(parts) == 1 or parts[1] in (path.name, "*" + path.name))
                and re.fullmatch(HEX, parts[0]) and (not explicit or parts[0] == explicit),
                f"{sidecar.name} 摘要或文件名不符，请核对可信来源和校验文件")
        if not (explicit or pinned_members):
            # A sidecar is trusted only in a protected directory supplied by the administrator.
            for p in (sidecar, *sidecar.parents):
                st = p.stat()
                require(st.st_uid in (0, os.geteuid()) and (not st.st_mode & 0o022 or
                        (p.is_dir() and st.st_mode & 0o1000)),
                        "校验文件或上级目录可被他人改写，请移至 root 私有目录或独立指定两个 SHA256")
        return parts[0]
    require(explicit and re.fullmatch(HEX, explicit),
            f"缺少 {sidecar.name}，请从可信渠道提供同名 .sha256 或指定对应的 --sealos-sha256 / --k8s-sha256")
    return explicit


def scan(root):
    require(root.is_dir() and root.resolve() == root, "离线目录不存在或包含链接，请指定真实本地目录")
    files, companions = [], []

    def inaccessible(error):
        raise RuntimeError("无法读取离线目录，请检查目录权限") from error

    for folder, dirs, names in os.walk(root, onerror=inaccessible):
        for name in dirs + names:
            p = Path(folder) / name
            require(not p.is_symlink() and (p.is_file() or p.is_dir()), "离线目录含链接或特殊文件，请只保留常规文件")
            if p.is_dir():
                # Never select a stale CLI or cluster image from an extracted companion.
                if name == "sealos-kit":
                    companions.append(p)
                    dirs.remove(name)
            elif name in (ADDONS, FULL):
                companions.append(p)
            else:
                files.append(p)

    def only(candidates, hint):
        require(len(candidates) == 1, f"发现 {len(candidates)} 个候选，{hint}")
        return candidates[0]

    cli = only([p for p in files if p.name.startswith("sealos_") and p.name.endswith(".tar.gz")],
               "请仅保留一个 sealos_X.Y.Z_linux_amd64.tar.gz")
    image = only([p for p in files if p.suffix == ".tar"],
                 "请仅保留一个 Kubernetes 镜像 .tar，移走增量包和其他镜像")
    companion = only(companions, MEDIA_HELP + "，仅保留一个来源")
    return cli, image, companion


def stage_inputs(a, kit):
    """Copy once into the new private workspace, then validate exactly what will be used."""
    from roundtrip import copy_local
    cli, image, companion = scan(a.offline_dir)
    match = re.fullmatch(host.SEALOS_NAME, cli.name)
    require(match, "Sealos 文件名或平台不符，请使用 sealos_X.Y.Z_linux_amd64.tar.gz")
    cli_sha = checksum(cli, a.sealos_sha256)
    image_sha = checksum(image, a.k8s_sha256)
    bundle = kit / BASE / "offline-bundle"
    client = bundle / "bin" / cli.name
    candidate = bundle / "images/input.tar"
    client.parent.mkdir(mode=0o700, parents=True)
    kit.chmod(0o700)
    candidate.parent.mkdir()
    for src, dst, size, sha in ((cli, client, 512 * 1024**2, cli_sha), (image, candidate, 2**31, image_sha)):
        copy_local(src, dst, size)
        require(digest(dst) == sha, f"{src.name} SHA256 不符，请从可信来源重新复制并核对摘要")
    cli_archive(client)
    ref = image_archive(candidate)
    version = compatibility(match[1], ref)
    named = re.search(r"(?:^|[-_])v?(\d+\.\d+\.\d+)(?=[._-])", image.name)
    require(not named or "v" + named[1] == version, "Kubernetes 文件名与镜像版本冲突，请核对导出文件及校验记录")
    candidate.rename(candidate.with_name(f"kubernetes-{version}.tar"))
    return {"cli": match[1], "cli_sha": cli_sha, "ref": ref, "image_sha": image_sha}, companion


def extract_addons(source, kit):
    """Use an allowlist of reviewed data. Never run a companion's entry or bundled checker."""
    if source.is_dir():
        from roundtrip import copy_local
        remaining = 2**31
        for name, expected in addons().items():
            target = kit / name
            target.parent.mkdir(parents=True, exist_ok=True)
            require((source / name).is_file() and (source / name).resolve() == source / name,
                    f"组件 {name} 缺失或含链接，" + MEDIA_HELP)
            copy_local(source / name, target, remaining)
            remaining -= target.stat().st_size
            require(digest(target) == expected, f"组件 SHA256 错误 {name}，" + MEDIA_HELP)
        return
    require(source.is_file() and source.resolve() == source and source.stat().st_size <= 2**31, MEDIA_HELP)
    if os.path.lexists(str(source) + ".sha256"):
        require(digest(source) == checksum(source, pinned_members=True), "组件来源 SHA256 不符，" + MEDIA_HELP)
    with tarfile.open(source, "r:") as tar:
        items = entries(tar)
        remaining = 2**31
        for name, expected in addons().items():
            item = items.get("sealos-kit/" + name)
            require(item and item.isfile() and 0 < item.size <= remaining,
                    f"缺少有效的 {name}，" + MEDIA_HELP)
            target = kit / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(item) as src, target.open("xb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            remaining -= item.size
            require(digest(target) == expected, f"组件 SHA256 错误 {name}，" + MEDIA_HELP)


def stage_kit(kit, selection, companion):
    extract_addons(companion, kit)
    base = kit / BASE
    (base / CHECKER).write_bytes(host.resource(CHECKER).encode())
    (base / "SHA256SUMS").write_text(manifest(selection), encoding="ascii")
    lock = kit / LOCK
    lock.touch(mode=0o600, exist_ok=False)
    lock.write_text(json.dumps(selection, sort_keys=True), encoding="ascii")
    shutil.copyfile(host.ENTRY, kit / "k8s.py")
    require(selected(base) == selection, "目标版本记录变化，请使用新任务目录")
    host.verify_files(base)
    return {str(p.relative_to(kit)): digest(p) for p in kit.rglob("*") if p.is_file()}


def check_charts(base, version):
    """Render the actual offline charts at the selected Kubernetes version, without a cluster."""
    bundle = base / "offline-bundle"
    with tempfile.TemporaryDirectory() as tmp:
        helm = Path(tmp) / "helm"
        with tarfile.open(bundle / "bin/helm-v3.21.0-linux-amd64.tar.gz") as tar:
            with tar.extractfile("linux-amd64/helm") as src, helm.open("xb") as dst:
                shutil.copyfileobj(src, dst)
        helm.chmod(0o700)
        render_charts(helm, bundle, version)


def render_charts(helm, bundle, version):
    for name, ns in (("cilium", "kube-system"), ("ingress-nginx", "ingress-nginx"),
                     ("metrics-server", "kube-system"), ("csi-driver-nfs", "kube-system")):
        chart, = (bundle / "charts").glob(name + "-[0-9]*.tgz")
        args = [helm, "template", name, chart, "-n", ns, "--kube-version", version]
        if name in ("cilium", "ingress-nginx"):
            args.extend(["-f", bundle / "values" / (name + "-values.yaml")])
        if name == "csi-driver-nfs":
            args += ["--set", "controller.runOnControlPlane=true", "--set", "controller.replicas=1"]
        try:
            sp.run(args, stdin=sp.DEVNULL, stdout=sp.DEVNULL, timeout=60, check=True)
        except (OSError, sp.SubprocessError) as exc:
            raise RuntimeError(f"{name} 无法按 {version} 渲染，请核对版本、组件包和临时目录执行权限") from exc
