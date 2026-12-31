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

import linux_packages
import offline as host
from offline import digest, require

COMPONENTS = "k8s-addons-amd64.tar.gz"
PLAIN_COMPONENTS = "k8s-addons-amd64.tar"
SPLIT = (COMPONENTS, PLAIN_COMPONENTS)
ADDONS = "sealos-addons-amd64.tar"  # v1.7.0, includes system packages
OVERLAY = "sealos-overlay-amd64.tar"
FULL = "sealos-kit-amd64.tar"
BASE = "sealos-k8s-offline"
LOCK = "official.lock"
CHECKER = "check-single-node-host.sh"
INSTALLER = "install-host-packages-offline.sh"
OPTIONS = "--sealos-tar、--k8s-tar、--addons-tar"
HEX = r"[a-f0-9]{64}"
VERSION = r"(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})\.(?:0|[1-9][0-9]{0,3})"
IMAGE = r"(?:[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/)*labring/kubernetes:v(" + VERSION + ")"
OCI_HELP = "请用 sealos save -o kubernetes.tar 导出单个 linux/amd64 的 labring/kubernetes（containerd）OCI 集群镜像"
MEDIA_HELP = f"请补齐 {COMPONENTS} 和 {linux_packages.ARCHIVE}，旧目录可用 {ADDONS} 或 {FULL}"


def addons():
    return {name: sha for sha, name in
            (line.split("  ") for line in host.resource("addons.lock").splitlines())}


def component_pins():
    return {n: sha for n, sha in addons().items()
            if n.startswith(BASE + "/offline-bundle/") or n == "tools/k9s_Linux_amd64.tar.gz"}


def require_full_name(path):
    require(path.name not in (*SPLIT, linux_packages.ARCHIVE, ADDONS, OVERLAY)
            and not path.name.startswith(("kubernetes-", "kubernetes.", "sealos_")),
            "--archive 只接收旧版完整包，分包首装请用 fresh 和 " + OPTIONS + " 或 --offline-dir")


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
        items = entries(tar)
        require(not any(n in ("index.json", "oci-layout") or n.startswith(("sealos-kit/", "blobs/"))
                        or n.endswith((".tar", ".tar.gz", ".tgz", ".deb", ".rpm")) for n in items),
                "--sealos-tar 混入了其他包，请使用独立的 Sealos 官方二进制归档")
        item = items.get("sealos")
        require(item and item.isfile() and item.mode & 0o111 and not item.mode & 0o6000
                and 64 <= item.size <= 512 * 1024**2, "归档缺少可执行的 sealos，请使用官方 Linux amd64 tar.gz")
        with tar.extractfile(item) as binary:
            header = binary.read(20)
            require(header.startswith(b"\x7fELF\x02\x01") and header[18:20] == b"\x3e\x00",
                    "Sealos CLI 架构不符，请更换 linux_amd64 安装包")


def check_image_layout(items):
    require({"index.json", "oci-layout"} <= items.keys() and all(
        n in ("index.json", "oci-layout", "blobs", "blobs/sha256")
        or re.fullmatch("blobs/sha256/" + HEX, n) for n in items),
        "--k8s-tar 只允许一个独立的 Kubernetes OCI 镜像，不能传组件包或混合包。" + OCI_HELP)


def image_archive(path):
    """Validate descriptors and payloads without extracting any layer to the filesystem."""
    with tarfile.open(path, "r:") as tar:
        items = entries(tar)
        check_image_layout(items)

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


def trusted_path(path):
    for p in (path, *path.parents):
        st = p.stat()
        require(st.st_uid in (0, os.geteuid()) and (not st.st_mode & 0o022 or
                (p.is_dir() and st.st_mode & 0o1000)),
                "校验文件或上级目录可被他人改写，请移至 root 私有目录或独立指定两个 SHA256")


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
            trusted_path(sidecar)
        return parts[0]
    require(explicit and re.fullmatch(HEX, explicit),
            f"缺少 {sidecar.name}，请从可信渠道提供对应 .sha256 或显式指定该文件的可信摘要")
    return explicit


def scan(root, *, split_only=False):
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
            elif name in (*SPLIT, ADDONS, FULL):
                companions.append(p)
            elif name != OVERLAY:
                files.append(p)

    def only(candidates, hint):
        alternative = "" if split_only else "，或直接指定 " + OPTIONS
        require(len(candidates) == 1, f"发现 {len(candidates)} 个候选，{hint}" + alternative)
        return candidates[0]

    cli = only([p for p in files if p.name.startswith("sealos_") and p.name.endswith(".tar.gz")],
               "请仅保留一个 sealos_X.Y.Z_linux_amd64.tar.gz")
    image = only([p for p in files if p.suffix == ".tar"],
                 "请仅保留一个 Kubernetes 镜像 .tar，移走增量包和其他镜像")
    if split_only:
        companion = only([p for p in companions if p.name == COMPONENTS], "请仅保留一个 " + COMPONENTS)
        packages = only([p for p in files if p.name == linux_packages.ARCHIVE],
                        "请仅保留一个 Linux 依赖包 " + linux_packages.ARCHIVE)
        return cli, image, companion, packages
    companion = only([p for p in companions if p.name in SPLIT] or companions,
                     MEDIA_HELP + "，仅保留一个来源")
    return cli, image, companion


def check_components(items):
    expected = {"sealos-kit/" + n for n in component_pins()}
    require({n for n, item in items.items() if item.isfile()} == expected,
            f"--addons-tar 必须是独立组件包 {COMPONENTS}，请移出 Sealos、Kubernetes 集群镜像、DEB 和 RPM，核对组件清单")


def check_roles(cli, image, companion):
    """Catch switched, mixed and duplicate inputs before making the initial SSH connection."""
    seen = set()
    for option, path, limit in (("--sealos-tar", cli, 512 * 1024**2),
                                ("--k8s-tar", image, 2**31), ("--addons-tar", companion, 2**31)):
        require(path.is_file() and path.resolve() == path and 0 < path.stat().st_size <= limit,
                f"{option} 文件缺失、大小异常或含链接，请指定独立的本地文件 {path}")
        stat = path.stat()
        identity = stat.st_dev, stat.st_ino
        require(identity not in seen, "三个归档不能是同一文件，请分别指定 " + OPTIONS)
        seen.add(identity)
    require(re.fullmatch(host.SEALOS_NAME, cli.name),
            "--sealos-tar 请指定官方 sealos_X.Y.Z_linux_amd64.tar.gz")
    try:
        # Only inspect the magic here. Decompress the CLI after checking its trusted digest.
        with cli.open("rb") as src:
            require(src.read(3) == b"\x1f\x8b\x08", "--sealos-tar 请指定独立的 Sealos gzip 归档")
        require(image.suffix == ".tar", "--k8s-tar 请指定未压缩的独立 .tar")
        with tarfile.open(image, "r:") as tar:
            check_image_layout(entries(tar))
        if companion.name.endswith(".tar.gz"):
            # Cheap role check. The full stream and its pins are checked in the integrity stage.
            with tarfile.open(companion, "r:gz") as tar:
                first = tar.next()
                require(first and first.name in {"sealos-kit/" + n for n in component_pins()},
                        "--addons-tar 请指定独立组件包 " + COMPONENTS)
        else:
            require(companion.suffix == ".tar", "--addons-tar 请指定 " + COMPONENTS)
            with tarfile.open(companion, "r:") as tar:
                check_components(entries(tar))
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise RuntimeError("离线包无法读取，请检查 " + OPTIONS + " 的顺序、格式和文件完整性") from exc


def package_source(a, companion):
    if a.packages_dir or a.packages_tar:
        return a.packages_dir or a.packages_tar
    if not (a.archives or companion.name in SPLIT):
        require(not a.packages_sha256, "旧版配套包没有独立的 Linux 依赖归档，请移除 --packages-sha256")
        return None
    roots = {companion.parent, a.offline_dir or companion.parent}
    candidates = [root / name for root in roots for name in (linux_packages.ARCHIVE, linux_packages.DIRECTORY)
                  if os.path.lexists(root / name)]
    require(len(candidates) <= 1, "有多份系统依赖，请用 --packages-tar 或 --packages-dir 只指定一份")
    if candidates:
        return candidates[0]
    name = linux_packages.ARCHIVE if companion.name.endswith(".tar.gz") else linux_packages.DIRECTORY
    return (a.offline_dir or companion.parent) / name


def check_packages(source, explicit=None):
    if source.name.endswith(".tar.gz"):
        require(source.resolve() == source and source.is_file() and 0 < source.stat().st_size <= 128 * 1024**2,
                "Linux 依赖包缺失、大小异常或路径含链接，" + linux_packages.HELP)
        require(checksum(source, explicit, pinned_members=True) == digest(source),
                "Linux 依赖包 SHA256 不符，" + linux_packages.HELP)
    else:
        require(not explicit, "--packages-sha256 只用于 Linux 依赖压缩包")
        pins = addons()
        if (source / "deb/nfs-server").exists():
            pins = linux_packages.extended(pins)
        linux_packages.inspect(source, pins)


def unpack_pinned(source, folder, prefix, pins, limit):
    """Read each compressed member once. Only write paths from our embedded allowlist."""
    pending = {prefix + "/" + n: n for n in pins}
    with tarfile.open(source, "r|gz", bufsize=1024 * 1024) as tar:
        for item in tar:
            name = pending.pop(item.name, None)
            require(name and item.isfile() and not item.issparse() and 0 < item.size <= limit,
                    f"{source.name} 有多余、重复或异常条目，请检查组件与 Linux 依赖归档")
            limit -= item.size
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(item) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            require(digest(target) == pins[name], f"归档内文件 SHA256 不符 {name}，请恢复可信原包")
    require(not pending, f"{source.name} 缺少必要文件，请恢复完整的原始压缩包")


def stage_packages(source, kit, explicit=None):
    pins = addons()
    if not source.name.endswith(".tar.gz"):
        require(not explicit, "--packages-sha256 只用于 Linux 依赖压缩包")
        if (source / "deb/nfs-server").exists():
            pins = linux_packages.extended(pins)
        linux_packages.stage(source, kit, pins)
        return
    check_packages(source, explicit)
    # Select between two complete, independently pinned layouts. Do not trust
    # hashes from the supplied manifest or admit arbitrary extra DEBs.
    extra = linux_packages.extended(pins)
    with tarfile.open(source, "r|gz") as archive:
        left = 128 * 1024**2
        count = len(linux_packages.layout(extra)) + 1
        for index, member in enumerate(archive):
            require(index < count and member.isfile() and not member.issparse() and 0 < member.size <= left,
                    "系统依赖归档多余或异常条目")
            left -= member.size
            if member.name == linux_packages.DIRECTORY + "/SHA256SUMS":
                expected = linux_packages.checksums(extra).encode("ascii")
                if member.size == len(expected) and archive.extractfile(member).read() == expected:
                    pins = extra
                break
    files = {path: pins[n] for path, n in linux_packages.layout(pins).items()}
    files["SHA256SUMS"] = hashlib.sha256(linux_packages.checksums(pins).encode("ascii")).hexdigest()
    with tempfile.TemporaryDirectory(dir=kit.parent) as tmp:
        unpack_pinned(source, Path(tmp), linux_packages.DIRECTORY, files, 128 * 1024**2)
        linux_packages.stage(Path(tmp), kit, pins)


def stage_inputs(a, kit):
    """Copy once into the new private workspace, then validate exactly what will be used."""
    from roundtrip import copy_local
    cli, image, companion = a.archives or scan(a.offline_dir)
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


def extract_addons(source, kit, *, explicit=None, strict=False):
    """Use an allowlist of reviewed data. Never run a companion's entry or bundled checker."""
    if source.is_dir():
        require(not strict and not explicit, "指定组件包时请提供独立的 " + COMPONENTS)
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
    compressed = source.name.endswith(".tar.gz")
    if compressed or explicit or os.path.lexists(str(source) + ".sha256"):
        require(digest(source) == checksum(source, explicit, pinned_members=True), "组件来源 SHA256 不符，" + MEDIA_HELP)
    if compressed:
        require(strict, "请将配套组件压缩包与 Linux 依赖分开指定")
        unpack_pinned(source, kit, "sealos-kit", component_pins(), 2**31)
        return
    with tarfile.open(source, "r:") as tar:
        items = entries(tar)
        if strict:
            check_components(items)
        remaining = 2**31
        pins = component_pins() if strict else addons()
        for name, expected in pins.items():
            item = items.get("sealos-kit/" + name)
            require(item and item.isfile() and 0 < item.size <= remaining,
                    f"缺少有效的 {name}，" + MEDIA_HELP)
            target = kit / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(item) as src, target.open("xb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            remaining -= item.size
            require(digest(target) == expected, f"组件 SHA256 错误 {name}，" + MEDIA_HELP)


def stage_kit(kit, selection, companion, *, explicit=None, packages_dir=None, packages_sha256=None,
              primary=None):
    split = packages_dir is not None or companion.name in SPLIT
    extract_addons(companion, kit, explicit=explicit, strict=split)
    base = kit / BASE
    if split:
        default = linux_packages.ARCHIVE if companion.name.endswith(".tar.gz") else linux_packages.DIRECTORY
        stage_packages(packages_dir or companion.parent / default, kit, packages_sha256)
        if primary:
            import profiles
            profiles.set_primary(kit, primary)
        (base / INSTALLER).write_bytes(host.resource(INSTALLER).encode())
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
