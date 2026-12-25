#!/usr/bin/env python3
"""联网下载并校验 GitHub Release 附件。分包用 --asset 指定文件名，旧版默认下载完整包。"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from urllib.request import Request, urlopen

import linux_packages
import official
from offline import SEALOS_NAME, digest, require

REPO = "chenzhibin-246/sealos-k8s-addon"
BASE = f"https://github.com/{REPO}/releases/download/"
API = f"https://api.github.com/repos/{REPO}/releases/"
CHUNK = 4 * 1024 * 1024
NETWORK = (OSError, HTTPException)


def request(url, start, end, total=None):
    headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
    if url.startswith(API):
        headers["Accept"] = "application/octet-stream"
    r = urlopen(Request(url, headers=headers), timeout=35 if total else 18)
    m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
    if not (r.url.startswith("https://") and r.status == 206 and m and
            (int(m[1]), int(m[2])) == (start, end) and int(m[3]) > end and
            (total is None or int(m[3]) == total)):
        r.close()
        raise RuntimeError("GitHub 返回的分段范围不匹配")
    return r, int(m[3])


def api_assets(version, name, expected):
    with urlopen(API + "tags/" + version, timeout=20) as response:
        require(response.url.startswith(API), "Release API 地址异常")
        release = json.load(response)
    require(release["tag_name"] == version and not release["draft"] and
            not release["prerelease"], "Release 版本或状态不符")
    result = []
    for filename in (name, name + ".sha256"):
        matches = [a for a in release["assets"] if a["name"] == filename]
        require(len(matches) == 1, "Release 附件缺失或重复")
        item = matches[0]
        require(item["state"] == "uploaded" and isinstance(item["id"], int) and
                item["url"] == API + "assets/" + str(item["id"]) and
                item["browser_download_url"] == BASE + version + "/" + filename,
                "Release 附件来源不符")
        result.append(item)
    require(result[0].get("digest") in (None, "sha256:" + expected), "API 摘要不符")
    return result


def resolve(version, name, expected, api):
    url = BASE + version + "/" + name
    if api:
        asset, sidecar = api_assets(version, name, expected)
        url = asset["url"]
        check = Request(sidecar["url"], headers={"Accept": "application/octet-stream"})
    else:
        check = url + ".sha256"
    with urlopen(check, timeout=15) as r:
        raw = r.read(1025)
        require(r.url.startswith("https://") and len(raw) <= 1024 and
                raw.decode("ascii").split() == [expected, name], "发布摘要不符")
        if api and sidecar.get("digest"):
            import hashlib
            require("sha256:" + hashlib.sha256(raw).hexdigest() == sidecar["digest"],
                    "校验文件摘要不符")
    r, size = request(url, 0, 0)
    with r:
        require(0 < size <= 2**31 and (not api or size == asset["size"]), "附件大小异常")
        print("来源", "GitHub Release API" if api else "GitHub Release", url,
              "bytes", size, flush=True)
        return r.url, size


def connect(version, name, expected, api=False):
    for attempt in range(5):
        try:
            return resolve(version, name, expected, api)
        except NETWORK as exc:
            if attempt == 4:
                raise RuntimeError("GitHub 下载入口暂不可用") from None
            print("下载入口连接异常", type(exc).__name__, "自动切换到",
                  "Release API" if not api else "Release 直链", flush=True)
            api = not api
            time.sleep(1 + attempt)


def transfer(cache, version, name, expected, jobs):
    signed, size = connect(version, name, expected)
    count = (size + CHUNK - 1) // CHUNK
    refresh = threading.Lock()
    stopping = threading.Event()

    def part(i):
        nonlocal signed
        path = cache / str(i)
        length = min(CHUNK, size - i * CHUNK)
        for attempt in range(10):
            if stopping.is_set():
                return
            require(not path.is_symlink() and (not path.exists() or
                    (path.is_file() and path.stat().st_nlink == 1)), "分段路径异常")
            have = path.stat().st_size if path.exists() else 0
            if have == length:
                return
            require(have < length, "本地分段超长")
            url = signed
            try:
                stream, _ = request(url, i*CHUNK + have, i*CHUNK + length - 1, size)
                with stream, path.open("ab") as dst:
                    shutil.copyfileobj(stream, dst, 65536)
                if path.stat().st_size == length:
                    return
            except NETWORK as exc:
                print("分段重试", i, attempt + 1, type(exc).__name__, flush=True)
                # Renew an expired redirect once for all concurrent readers.
                if attempt in (2, 6) or getattr(exc, "code", None) in (401, 403, 618):
                    with refresh:
                        if signed == url:
                            signed, total = connect(version, name, expected, api=True)
                            require(total == size, "分段续传时附件大小变化")
            stopping.wait(min(attempt + 1, 8))
        raise RuntimeError(f"分段 {i} 未完成，重跑同一命令可续传")

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        try:
            for done, job in enumerate(as_completed(pool.submit(part, i) for i in range(count)), 1):
                job.result()
                if done % 10 == 0 or done == count:
                    print(f"完成分段 {done}/{count}", flush=True)
        finally:
            stopping.set()
    return size, [cache / str(i) for i in range(count)]


def fetch(version, expected, overlay, jobs, asset=None):
    require(re.fullmatch(r"v\d+\.\d+\.\d+", version) and re.fullmatch("[0-9a-f]{64}", expected)
            and 1 <= jobs <= 64, "需要正式版本号、可信的 SHA256 值及 1 至 64 个线程")
    name = official.OVERLAY if overlay else official.FULL
    if asset is not None:
        require(not overlay and (asset in (official.COMPONENTS, linux_packages.ARCHIVE, "k8s.py")
                or re.fullmatch(SEALOS_NAME, asset)
                or re.fullmatch(r"kubernetes-v" + official.VERSION + r"\.tar", asset)),
                "--asset 请使用 Release 上的独立安装文件名")
        name = asset
    elif tuple(map(int, version[1:].split("."))) >= (1, 8, 0):
        raise RuntimeError("分包发布请用 download --asset 指定附件文件名。新机请备齐分包后使用 fresh --offline-dir")
    dest = Path(name)
    checksum = Path(name + ".sha256")
    require(not os.path.lexists(dest) and not os.path.lexists(checksum), "目标已存在，请使用空目录")
    cache = Path(".sealos-parts-" + expected)
    cache.mkdir(mode=0o700, exist_ok=True)
    require(not cache.is_symlink() and cache.stat().st_uid == os.geteuid()
            and not cache.stat().st_mode & 0o077, "分段目录不可信")
    fd = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        size, pieces = transfer(cache, version, name, expected, jobs)
        with tempfile.TemporaryDirectory(dir=".") as tmp:
            final = Path(tmp) / name
            with final.open("xb") as dst:
                for path in pieces:
                    with path.open("rb") as src:
                        shutil.copyfileobj(src, dst)
            if final.stat().st_size != size or digest(final) != expected:
                for path in pieces:
                    path.unlink()
                raise RuntimeError("SHA256 不符，已清除错误分段")
            os.link(final, dest)
            with checksum.open("x") as f:
                f.write(expected + "  " + name + "\n")
        for path in pieces:
            path.unlink()
        cache.rmdir()
    finally:
        os.close(fd)
    print(name, size, "SHA256 OK", expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--sha256", required=True)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--overlay", action="store_true", help="旧版增量包")
    source.add_argument("--asset", help="独立附件文件名，自动核对同名 .sha256")
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    try:
        fetch(args.version, args.sha256, args.overlay, args.jobs, args.asset)
    except (OSError, RuntimeError, ValueError, KeyError, HTTPException) as exc:
        parser.exit(1, f"下载失败 {exc if isinstance(exc, RuntimeError) else type(exc).__name__}\n")
