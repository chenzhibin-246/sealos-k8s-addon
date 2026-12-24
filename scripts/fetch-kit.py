#!/usr/bin/env python3
"""Download one GitHub release with resumable, verified HTTPS byte ranges."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib.request import Request, urlopen

from offline import digest, require

BASE = "https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/"
CHUNK = 4 * 1024 * 1024


def request(url, start, end, total=None):
    req = Request(url, headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"})
    r = urlopen(req, timeout=35)
    m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
    if not (r.url.startswith("https://") and r.status == 206 and m and
            (int(m[1]), int(m[2])) == (start, end) and int(m[3]) > end and
            (total is None or int(m[3]) == total)):
        r.close()
        raise RuntimeError("GitHub 返回的分段范围不匹配")
    return r, int(m[3])


def fetch(version, expected, overlay, jobs):
    require(re.fullmatch(r"v\d+\.\d+\.\d+", version) and re.fullmatch("[0-9a-f]{64}", expected),
            "需要正式版本号和可信的 SHA256 值")
    name = "sealos-overlay-amd64.tar" if overlay else "sealos-kit-amd64.tar"
    url = BASE + version + "/" + name
    dest = Path(name)
    checksum = Path(name + ".sha256")
    require(not os.path.lexists(dest) and not os.path.lexists(checksum), "目标已存在，请使用空目录")
    with urlopen(url + ".sha256", timeout=30) as r:
        data = r.read(1024).decode("ascii")
        require(r.url.startswith("https://") and data.split() == [expected, name], "发布摘要不符")
    cache = Path(".sealos-parts-" + expected)
    cache.mkdir(mode=0o700, exist_ok=True)
    require(not cache.is_symlink() and cache.stat().st_uid == os.geteuid()
            and not cache.stat().st_mode & 0o077, "分段目录不可信")
    r, size = request(url, 0, 0)
    with r:
        signed = r.url
    require(0 < size <= 2**31, "附件大小异常")
    count = (size + CHUNK - 1) // CHUNK

    def part(i):
        path = cache / str(i)
        length = min(CHUNK, size - i * CHUNK)
        for attempt in range(6):
            require(not path.is_symlink() and (not path.exists() or
                    (path.is_file() and path.stat().st_nlink == 1)), "分段路径异常")
            have = path.stat().st_size if path.exists() else 0
            if have == length:
                return path
            require(have < length, "本地分段超长")
            try:
                stream, _ = request(url if attempt else signed, i*CHUNK + have,
                                    i*CHUNK + length - 1, size)
                with stream, path.open("ab") as dst:
                    shutil.copyfileobj(stream, dst, 65536)
                if path.stat().st_size == length:
                    return path
            except OSError:
                if attempt == 5:
                    raise
            time.sleep(attempt + 1)
        raise RuntimeError(f"分段 {i} 未完成，重跑同一命令可续传")

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        pieces = list(pool.map(part, range(count)))
    with tempfile.TemporaryDirectory(dir=".") as tmp:
        final = Path(tmp) / name
        with final.open("xb") as dst:
            for path in pieces:
                with path.open("rb") as src:
                    shutil.copyfileobj(src, dst)
        if digest(final) != expected:
            for path in pieces:
                path.unlink()
            raise RuntimeError("SHA256 不符，已清除错误分段")
        os.link(final, dest)
        with checksum.open("x") as f:
            f.write(data)
    for path in pieces:
        path.unlink()
    cache.rmdir()
    print(name, size, "SHA256 OK", expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--overlay", action="store_true")
    parser.add_argument("--jobs", type=int, default=8, choices=range(1, 33))
    args = parser.parse_args()
    try:
        fetch(args.version, args.sha256, args.overlay, args.jobs)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"下载失败 {exc}\n")
