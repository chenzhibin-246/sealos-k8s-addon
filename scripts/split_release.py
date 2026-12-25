"""Fetch only the four reviewed archives. Both ends verify the Master's pins."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import re
import subprocess as sp
import threading
from urllib.request import urlopen

import linux_packages
import official
import offline as host
from offline import digest, read, require, run

TAG = r"v\d+\.\d+\.\d+"
REMOTE = r"/var/tmp/sealos-media\.[a-zA-Z0-9]{10}"
CAP = 2**31


def pins(version, checksums=None):
    require(re.fullmatch(TAG, version or ""), "分包版本格式应为 vX.Y.Z")
    if checksums:
        p = checksums.absolute()
        require(p.resolve() == p and p.is_file() and p.stat().st_size <= 4096,
                "请提供从可信渠道取得的本地 SHA256SUMS 普通文件")
        official.trusted_path(p)
        text = p.read_text("ascii")
    elif host.EMBEDDED is not None:
        text = host.EMBEDDED.get("release/" + version, "")
    else:
        path = host.KIT / "releases" / version / "SHA256SUMS"
        text = path.read_text("ascii") if path.is_file() else ""
    require(text, "本入口没有该版本的可信清单，请指定 --release-checksums 或使用 --offline-dir")
    roles = (host.SEALOS_NAME, r"kubernetes-v" + official.VERSION + r"\.tar",
             re.escape(official.COMPONENTS), re.escape(linux_packages.ARCHIVE), r"k8s\.py")
    by_role = {}
    for line in text.splitlines():
        entry = re.fullmatch(r"([a-f0-9]{64})  ([A-Za-z0-9_.-]+)", line)
        require(entry, "SHA256SUMS 格式异常")
        idx = next((i for i, rx in enumerate(roles) if re.fullmatch(rx, entry[2])), None)
        require(idx is not None and idx not in by_role, "分包缺失、重复或含未知文件")
        by_role[idx] = (entry[2], entry[1])
    require(all(i in by_role for i in range(4)), "SHA256SUMS 缺少四个独立分包")
    # Never execute or install an older release's copy of k8s.py.
    return dict(by_role[i] for i in range(4))


def online(version):
    try:
        with urlopen("https://api.github.com/repos/chenzhibin-246/sealos-k8s-addon/releases/tags/"
                     + version, timeout=6) as r:
            return r.status == 200
    except OSError:
        print("Master 无法访问 GitHub Release API，改由 Worker 联网备料", flush=True)
        return False


def verify(folder, expected):
    require({p.name for p in folder.iterdir()} ==
            {n + ext for n in expected for ext in ("", ".sha256")}, "分包目录应仅包含四个归档及四个校验文件")
    for name, sha in expected.items():
        path = folder / name
        side = folder / (name + ".sha256")
        require(all(p.is_file() and p.resolve() == p for p in (path, side))
                and side.stat().st_size <= 1024 and side.read_text("ascii").split() == [sha, name]
                and 0 < path.stat().st_size <= CAP and digest(path) == sha,
                name + " 主机复验不通过，请检查可信清单和传输来源")
        print("Master SHA256 OK", name, sha, flush=True)


@contextmanager
def staging(worker, ssh):
    def remote(*argv):
        return read(*ssh(worker, argv), stdin=sp.DEVNULL, timeout=40)
    folder = remote("mktemp", "-d", "/var/tmp/sealos-media.XXXXXXXXXX")
    require(re.fullmatch(REMOTE, folder), "Worker 暂存路径异常")
    entry = Path(folder) / "k8s.py"
    try:
        require(int(remote("python3", "-I", "-B", "-c",
                           "import shutil,sys;print(shutil.disk_usage(sys.argv[1]).free)", folder))
                >= 5 * 1024**3, "Worker /var/tmp 需至少 5 GiB 用于下载和合并分段")
        with host.ENTRY.open("rb") as src:
            run(*ssh(worker, ["sh", "-ec", 'umask 077; set -C; cat > "$1"', "sh", entry]),
                stdin=src, timeout=60)
        require(remote("sha256sum", entry).split()[0] == digest(host.ENTRY), "Worker 下载入口摘要不符")
        yield entry
    finally:
        remote("python3", "-I", "-B", "-c",
               "import shutil,sys;shutil.rmtree(sys.argv[1])", folder)


def receive(ssh, worker, folder, dest, expected):
    for name, sha in expected.items():
        for suffix, limit in ((".sha256", 1024), ("", CAP)):
            target = dest / (name + suffix)
            source = folder / target.name
            cmd = ssh(worker, ["python3", "-I", "-B", "-c", SENDER, source, limit])
            with target.open("xb") as out:
                run(*cmd, stdin=sp.DEVNULL, stdout=out, timeout=1200)
            if suffix:
                require(target.stat().st_size <= limit and target.read_text("ascii").split() == [sha, name],
                        "Worker 回传校验文件与 Master 可信清单不符 " + name)
        print("Worker SSH 回传", name, target.stat().st_size, "bytes", flush=True)


SENDER = """import os,stat,sys,shutil
from pathlib import Path
p=Path(sys.argv[1])
if p.resolve()!=p or not p.is_file(): sys.exit('分包来源含链接或不是普通文件')
with p.open('rb') as f:
    st=os.fstat(f.fileno())
    if not stat.S_ISREG(st.st_mode) or not 0<st.st_size<=int(sys.argv[2]): sys.exit('分包大小异常')
    shutil.copyfileobj(f,sys.stdout.buffer,1024*1024)
"""


def download(a, root, ssh):
    version = a.split_release
    expected = pins(version, a.release_checksums)
    remote = a.source_on_worker or not online(version)
    source = "Worker" if remote else "Master"
    dest = root / "media"
    dest.mkdir(mode=0o700)
    lock = threading.Lock()
    # Share the requested connection budget. Most bytes are in OCI and add-ons.
    extra = max(0, a.jobs - 4)
    weights = (extra // 13, extra // 3, extra - extra // 3 - extra // 13, 0)
    print(source, "从 GitHub Release 下载四个分包", version, flush=True)
    with (root / "download.log").open("x") as log:
        def batch(entry):
            def fetch(item):
                i, name = item
                command = ["python3", "-I", "-B", "-u", entry, "download", "--version", version,
                           "--asset", name, "--sha256", expected[name], "--jobs", str(1 + weights[i])]
                if remote:
                    command = ssh(a.worker_ip, ["sh", "-ec", 'cd "$1"; shift; exec "$@"',
                                                 "sh", entry.parent, *command])
                with sp.Popen(command, cwd=dest, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.STDOUT,
                              text=True, errors="replace") as proc:
                    for line in proc.stdout:
                        with lock:
                            print(name, line.rstrip(), file=log, flush=True)
                            print(name, line.rstrip(), flush=True)
                    require(proc.wait() == 0, f"{source} 下载 {name} 失败，检查 download.log 及发布摘要")
            with ThreadPoolExecutor(max_workers=min(a.jobs, 4)) as pool:
                list(pool.map(fetch, enumerate(expected)))
        if remote:
            with staging(a.worker_ip, ssh) as entry:
                batch(entry)
                receive(ssh, a.worker_ip, entry.parent, dest, expected)
        else:
            batch(host.ENTRY)
    verify(dest, expected)
    a.offline_dir = dest
    return {"分包来源": f"GitHub Release {version}，{source} 下载" +
            ("，经 SSH 内网回传" if remote else "") + "，Master 复验 4/4",
            **{"SHA256 " + name: sha for name, sha in expected.items()}}
