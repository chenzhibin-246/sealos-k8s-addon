"""Optional first contact using an independently verified SSH host fingerprint."""
import re
import subprocess as sp

from offline import KEY, read, require, run

AUTHORIZE = r"""
from pathlib import Path
import os, sys
os.umask(0o077)
auth = Path('/root/.ssh/authorized_keys')
if auth.resolve() != auth or not auth.is_file() or auth.stat().st_uid != 0:
    sys.exit('缺少可信的原始 SSH 授权文件')
line = sys.stdin.read().strip()
old = auth.read_text()
if line not in old.splitlines():
    if line.split()[2] in old:
        sys.exit('已存在其他权限的同一部署公钥')
    with auth.open('a') as f:
        f.write(('' if old.endswith('\n') else '\n') + line + '\n')
"""


def verified_host(ip, key, fingerprint):
    require(key.is_absolute() and key.resolve() == key and key.is_file()
            and key.stat().st_uid == 0 and not key.stat().st_mode & 0o077,
            "初始登录密钥须为本机 root 私有的绝对路径")
    require(re.fullmatch(r"SHA256:[a-zA-Z0-9/+]{43}", fingerprint), "需要独立核验的主机指纹")
    host = read("ssh-keyscan", "-T", "6", "-t", "ed25519", ip, stderr=sp.DEVNULL)
    require(re.fullmatch(re.escape(ip) + r" ssh-ed25519 [a-zA-Z0-9/+=]+", host)
            and read("ssh-keygen", "-lf", "-", input=host + "\n").split()[1] == fingerprint,
            "远端 Ed25519 主机指纹不匹配")
    return host


def already_known(trust, ip, host):
    if not trust.exists() and not trust.is_symlink():
        return False
    require(trust.resolve() == trust and trust.is_file(), "请检查 Master 的 known_hosts 文件")
    found = sp.run(["ssh-keygen", "-F", ip, "-f", trust], capture_output=True, text=True)
    if found.returncode == 1 and not found.stderr:
        return False
    require(found.returncode == 0 and any(s.split()[1:3] == host.split()[1:3]
            for s in found.stdout.splitlines()), "已有不同主机密钥，请核实 " + ip)
    return True


def bootstrap(master, ip, key, fingerprint, ssh, append_line):
    host = verified_host(ip, key, fingerprint)
    trust = KEY.parent / "known_hosts"
    require(trust.resolve() == trust and trust.is_file(), "缺少原始 Master 信任记录")
    if not already_known(trust, ip, host):
        append_line(trust, host)
    pub = KEY.with_suffix(".pub").read_text().strip()
    require(re.fullmatch(r"ssh-ed25519 \S+ sealos-default", pub) and
            read("ssh-keygen", "-y", "-P", "", "-f", KEY).split()[:2] == pub.split()[:2],
            "部署密钥不匹配")
    cmd = ssh(ip, ["python3", "-B", "-c", AUTHORIZE])
    cmd[cmd.index("-i") + 1] = str(key)
    run(*cmd, input=f'from="{master}",no-agent-forwarding,no-X11-forwarding {pub}\n', timeout=30)
    require(read(*ssh(ip, ["id", "-u"]), stdin=sp.DEVNULL) == "0", "部署密钥认证失败")
