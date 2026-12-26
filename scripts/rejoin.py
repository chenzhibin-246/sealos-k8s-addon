"""Bridge a deliberate master key rotation without retaining its old private key."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tempfile
import time

from offline import KEY, ipv4, read, require, run

# Only run through the existing, host-key-checked SSH connection. No private
# keys, scripts from the target or shell fragments from the job are accepted.
UPDATE = r"""
import base64, fcntl, hashlib, json, os, re, sys, tempfile
from pathlib import Path
data = json.load(sys.stdin)
if Path('/etc/machine-id').read_text().strip() != data['machine']:
    sys.exit('Worker machine-id 已变化')
auth = Path('/root/.ssh/authorized_keys')
if auth.resolve() != auth or not auth.is_file() or auth.stat().st_uid or auth.stat().st_mode & 0o022:
    sys.exit('SSH 授权文件路径或权限异常')
prefix = 'from="' + data['master'] + '",no-agent-forwarding,no-X11-forwarding ssh-ed25519 '
def fingerprint(line):
    if line.startswith(prefix) and re.fullmatch('[A-Za-z0-9+/]{68} sealos-default', line[len(prefix):]):
        raw = base64.b64decode(line.split()[2], validate=True)
        return 'SHA256:' + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=')
with auth.open('r+') as src:
    fcntl.flock(src, fcntl.LOCK_EX)
    # Preserve non-project entries byte for byte, including CRLF and comments.
    old = src.buffer.read().decode()
    lines = old.splitlines(keepends=True)
    entries = [s.rstrip('\r\n') for s in lines]
    owned = [fingerprint(s) for s in entries]
    wanted = data['retire']
    # A comment by itself is never evidence of ownership. Only exact records
    # installed by this Master are candidates, not generic or other-source keys.
    managed = sorted(fp for fp in owned if fp)
    def outside(bridge):
        return hashlib.sha256(''.join(s for s, e, fp in zip(lines, entries, owned)
                                      if not fp and e!=bridge).encode()).hexdigest()
    if data['mode']=='inventory':
        if len(managed)!=len(set(managed)):
            sys.exit('部署授权重复，拒绝自动轮换')
        for s, fp in zip(entries, owned):
            if fp and not base64.b64decode(s.split()[2],validate=True).startswith(
                    b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20'):
                sys.exit('非标准 Ed25519 部署授权，拒绝自动轮换')
        print(json.dumps(dict(managed=managed, outside=outside(data.get('bridge')))))
        sys.exit(0)
    if 'outside' in data:
        if outside(data.get('bridge')) != data['outside']:
            sys.exit('其他 SSH 登录授权已变化，拒绝改写')
        allowed = set(wanted)
        if data.get('line'):
            allowed.add(fingerprint(data['line']))
        if len(managed)!=len(set(managed)) or not set(managed)<=allowed:
            sys.exit('本次记录之外的部署授权已变化，拒绝改写')
    if data['mode'] in ('check', 'stage'):
        if not all(owned.count(fp)==1 for fp in wanted):
            sys.exit('旧部署公钥没有唯一匹配，拒绝变更')
        if data['mode']=='check':
            sys.exit(0)
    exact = data.get('line')
    if data['mode']=='prune':
        if entries.count(exact)!=1 or not fingerprint(exact):
            sys.exit('新部署公钥未唯一确认')
        if any(owned.count(fp)>1 for fp in wanted) or entries.count(data['bridge'])>1:
            sys.exit('重复的旧授权，拒绝删除')
        keep = [s for s, e, fp in zip(lines, entries, owned)
                if e==exact or (e!=data['bridge'] and fp not in wanted)]
        new = ''.join(keep)
    else:
        if exact in entries:
            sys.exit(0)
        if exact.split()[2] in old:
            sys.exit('拒绝修改已有的其他密钥权限')
        new = old + ('' if old.endswith('\n') else '\n') + exact + '\n'
    if old != new:
        with tempfile.NamedTemporaryFile(mode='w',dir=auth.parent,delete=False) as out:
            out.write(new)
            out.flush()
            os.fsync(out.fileno())
        if auth.stat().st_ino!=os.fstat(src.fileno()).st_ino or auth.read_bytes()!=old.encode():
            os.unlink(out.name)
            sys.exit('授权文件已变化')
        os.replace(out.name,auth)
"""


def location(ip):
    return KEY.parent / ("sealos-rejoin-" + ipv4(ip))


def credential(ip, key, ssh, command):
    args = ssh(ip, command)
    args[args.index("-i") + 1] = str(key)
    args[1:1] = ["-o", "IdentityAgent=none", "-o", "ControlPath=none",
                 "-o", "PreferredAuthentications=publickey"]
    return args


def pair(key):
    pub = Path(str(key) + ".pub")
    require(key.resolve() == key and pub.resolve() == pub and key.is_file() and pub.is_file()
            and key.stat().st_uid == pub.stat().st_uid == 0 and not key.stat().st_mode & 0o077,
            "部署密钥路径或权限错误")
    value = pub.read_text().strip()
    require(re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68} sealos-default", value)
            and read("ssh-keygen", "-y", "-P", "", "-f", key).split()[:2] == value.split()[:2],
            "专用密钥对不匹配")
    return value


def update(job, ssh, key, mode, line=None):
    cmd = credential(job["ip"], key, ssh, ["python3", "-B", "-c", UPDATE])
    run(*cmd, input=json.dumps(dict(job, mode=mode, line=line)), timeout=25)


def inventory(job, ssh, key):
    cmd = credential(job["ip"], key, ssh, ["python3", "-I", "-B", "-c", UPDATE])
    result = json.loads(read(*cmd, input=json.dumps(dict(job, mode="inventory")), timeout=25))
    require(re.fullmatch("[a-f0-9]{64}", result["outside"]) and
            all(re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", f) for f in result["managed"]),
            "部署授权指纹清单无效")
    return result


def reconcile(master, ip, machine, ssh):
    """Retire stale exact-source project records only after testing the active key."""
    job = dict(master=ipv4(master), ip=ipv4(ip), machine=machine, retire=[], bridge=None)
    pub = pair(KEY)
    active = read("ssh-keygen", "-lf", "-", input=pub + "\n").split()[1]
    line = f'from="{master}",no-agent-forwarding,no-X11-forwarding ' + pub
    verify(job, ssh, KEY)
    before = inventory(job, ssh, KEY)
    require(active in before["managed"], "未确认本次部署授权，拒绝回收旧公钥")
    job.update(retire=[k for k in before["managed"] if k != active], outside=before["outside"])
    if job["retire"]:
        update(job, ssh, KEY, "prune", line)
        verify(job, ssh, KEY)
        require(inventory(job, ssh, KEY) == dict(managed=[active], outside=job["outside"]),
                "部署密钥或其他登录授权复验失败")
    return job["retire"]


def verify(job, ssh, key):
    result = read(*credential(job["ip"], key, ssh, ["cat", "/etc/machine-id"]),
                  stdin=sp.DEVNULL, timeout=20)
    require(result == job["machine"], "重加目标身份变化")


def check(master, target, retire, ssh):
    ip = target["ip"]
    path = location(ip)
    require(not os.path.lexists(path), "已有临时重加凭据，先核实上次任务")
    old = read("ssh-keygen", "-lf", "-", input=pair(KEY) + "\n").split()[1]
    require(all(re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fp) for fp in retire),
            "旧公钥需要完整 SHA256 指纹")
    info = dict(master=ipv4(master), ip=ip, machine=target["machine"], uid=target["uid"],
                retire=sorted(set([old, *retire])))
    verify(info, ssh, KEY)
    found = inventory(info, ssh, KEY)
    require(set(info["retire"]) <= set(found["managed"]), "当前或指定的旧部署公钥未唯一匹配")
    info.update(retire=found["managed"], outside=found["outside"])
    update(info, ssh, KEY, "check")
    print("核实待轮换的同来源部署公钥", len(info["retire"]), *info["retire"], flush=True)
    return info


def load(master, ip):
    path = location(ip)
    require(path.resolve() == path and path.is_dir() and path.stat().st_uid == 0
            and not path.stat().st_mode & 0o077, "重加凭据目录不可信")
    state = path / "job.json"
    require(state.resolve() == state and state.is_file() and state.stat().st_uid == 0
            and not state.stat().st_mode & 0o022, "重加凭据记录不可信")
    info = json.loads(state.read_text())
    require(info["master"] == master and info["ip"] == ip, "重加凭据地址不匹配")
    require(re.fullmatch(r'from="' + re.escape(master) + r'",restrict,expiry-time="\d{14}" ' +
                         re.escape(pair(path / "identity")), info["bridge"]),
            "临时密钥不匹配")
    return info


def for_fresh(master, ip, supplied):
    """Resolve an intentional handoff without renaming or copying any key."""
    path = location(ip)
    if not os.path.lexists(path):
        require(supplied, "未找到临时重加凭据，新机请提供 --bootstrap-key")
        return None
    require(supplied in (None, path / "identity"), "已有临时重加凭据，请核对后省略 --bootstrap-key")
    job = load(master, ip)
    require(job["expires"] > time.time() + 900, "临时重加凭据已过期或即将过期，请重新核实授权")
    return job


def stage(info, ssh):
    path = location(info["ip"])
    if not os.path.lexists(path):
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            key = Path(tmp) / "identity"
            run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key, "-C", "sealos-default")
            # OpenSSH 8.7 interprets expiry-time in the server's time zone.
            until = read(*credential(info["ip"], KEY, ssh, ["date", "-d", "+2 hours",
                                                            "+%Y%m%d%H%M%S"]), timeout=15)
            require(re.fullmatch(r"\d{14}", until), "未能取得目标主机的授权到期时间")
            line = ('from="' + info["master"] + '",restrict,expiry-time="' +
                    until + '" ' + pair(key))
            (Path(tmp) / "job.json").write_text(json.dumps(dict(info, bridge=line, expires=time.time()+7200)))
            os.rename(tmp, path)
    job = load(info["master"], info["ip"])
    require(all(job[k] == v for k, v in info.items()), "临时凭据不属于本次移除")
    update(job, ssh, KEY, "stage", job["bridge"])
    verify(job, ssh, path / "identity")
    print("已验证限来源、两小时有效的重加凭据", info["ip"])


def precheck(master, uid, ssh):
    for path in KEY.parent.glob("sealos-rejoin-*"):
        ip = ipv4(path.name[len("sealos-rejoin-"):])
        job = load(master, ip)
        if job["cluster"] == uid:
            require(job["expires"] > time.time() + 900, "重加授权即将到期，拒绝重装")
            verify(job, ssh, path / "identity")
            print("重装前已验证 Worker 临时授权", ip)


def consume(master, ip, ssh):
    path = location(ip)
    job = load(master, ip)
    pub = pair(KEY)
    line = f'from="{master}",no-agent-forwarding,no-X11-forwarding ' + pub
    if "outside" in job:
        current = read("ssh-keygen", "-lf", "-", input=pub + "\n").split()[1]
        # A newly generated key is absent by construction. Do not generate
        # a failed SSH login just to decide whether to authorize it.
        if current not in job["retire"] and job["expires"] > time.time():
            try:
                verify(job, ssh, path / "identity")
            except sp.CalledProcessError:
                # A previous successful prune can precede local cleanup.
                # Only an independent login below can establish that fact.
                print("限时授权已不可用，单独验证当前部署密钥", ip, flush=True)
            else:
                update(job, ssh, path / "identity", "authorize", line)
        verify(job, ssh, KEY)
    else:
        # Legacy jobs did not record the previous authorization inventory.
        try:
            verify(job, ssh, KEY)
        except sp.CalledProcessError:
            require(job["expires"] > time.time(), "临时授权已到期，请使用已核实的初始登录密钥和主机指纹")
            verify(job, ssh, path / "identity")
            update(job, ssh, path / "identity", "authorize", line)
            verify(job, ssh, KEY)
    update(job, ssh, KEY, "prune", line)
    verify(job, ssh, KEY)
    if "outside" in job:
        require(pub == pair(KEY), "部署密钥在轮换期间发生变化")
        # Do not exclude the bridge from the final digest. Its presence must fail.
        final = inventory(dict(job, bridge=None), ssh, KEY)
        require(final == {"managed": [current], "outside": job["outside"]},
                "其他登录授权、临时凭据回收或新部署密钥复验失败")
        print("部署公钥轮换复核通过", ip, current, "旧授权清单", len(job["retire"]), "其他授权未改变")
    shutil.rmtree(path)
    print("当前部署密钥验证成功，已回收临时凭据及匹配的历史授权", ip)
