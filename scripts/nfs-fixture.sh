#!/bin/bash
# Temporary NFSv4.1 service on loopback only. Run from a private disposable directory.
set -euo pipefail
worker=$1
deb=$2
shift 2
test "$#" -gt 0
echo "45d38cb8e10bfa42aba149067a6ed31b1741e679a5903f3b3c164b1a93dfc35c  $deb" | sha256sum -c -
client=(ssh -T -i /root/.ssh/id_sealos-install -o IdentitiesOnly=yes -o IdentityAgent=none
        -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10)
check_port='set -eu; test -z "$(ss -Hln "( sport = :2049 )")"; test -z "$(findmnt -rn -t nfs,nfs4 || :)"'
bash -c "$check_port"
"${client[@]}" "root@$worker" "$check_port"
dpkg-deb -x "$deb" tool
mkdir export state
chmod 0777 export
cat >server.sh <<'SERVER'
set -euo pipefail
test "$(readlink /proc/self/ns/net)" != "$1"
test "$(readlink /proc/self/ns/mnt)" != "$2"
export PATH="$PWD/tool/usr/sbin:$PATH"
ip link set lo up
mount --bind "$PWD/state" /var/lib/nfs
mkdir -p /var/lib/nfs/{v4recovery,sm,sm.bak}
touch /var/lib/nfs/{etab,rmtab,xtab}
if mountpoint -q /proc/fs/nfsd; then umount /proc/fs/nfsd; fi
mount -t nfsd nfsd /proc/fs/nfsd
finish() {
  set +e
  if [ -n "${relay:-}" ]; then kill "$relay"; fi
  if [ -n "${mountd:-}" ]; then kill "$mountd"; fi
  rpc.nfsd 0
  exportfs -au
  umount /proc/fs/nfsd
}
trap finish EXIT
exportfs -i -o sync,rw,no_subtree_check,fsid=0,root_squash "127.0.0.1:$PWD/export"
rpc.mountd --foreground -N 3 -p 20048 &
mountd=$!
rpc.nfsd -H 127.0.0.1 -N 3 -V 4 4
socat UNIX-LISTEN:"$PWD/loop.sock",fork TCP4:127.0.0.1:2049,lowport &
relay=$!
for i in $(seq 1 1200); do
  if [ -e done ]; then exit 0; fi
  kill -0 "$mountd" "$relay"
  sleep 1
done
exit 1
SERVER
cleanup() {
  rc=$?
  set +e
  for pid in "${tunnel:-}" "${outer:-}"; do
    if [ -n "$pid" ]; then kill "$pid"; wait "$pid" 2>/dev/null; fi
  done
  touch done
  wait "$server" || rc=1
  bash -c "$check_port" || rc=1
  "${client[@]}" "root@$worker" "$check_port" || rc=1
  if [ "$rc" = 0 ]; then echo "NFS fixture stopped, no mounts or listeners"; fi
  exit "$rc"
}
unshare --mount --net bash server.sh "$(readlink /proc/self/ns/net)" "$(readlink /proc/self/ns/mnt)" &
server=$!
trap cleanup EXIT
for i in $(seq 1 30); do
  if [ -S loop.sock ]; then break; fi
  kill -0 "$server"
  sleep 0.5
done
test -S loop.sock
socat TCP4-LISTEN:2049,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:"$PWD/loop.sock" &
outer=$!
sleep 1
kill -0 "$outer"
"${client[@]}" -o ExitOnForwardFailure=yes -o ServerAliveInterval=10 -N \
  -R 127.0.0.1:2049:127.0.0.1:2049 "root@$worker" &
tunnel=$!
for i in $(seq 1 15); do
  kill -0 "$tunnel"
  if "${client[@]}" "root@$worker" 'ss -Hln4t "( sport = :2049 )" | grep -F 127.0.0.1:2049'; then
    "$@" --nfs-server 127.0.0.1 --nfs-share /
    test -z "$(ls -A export)"
    echo 'NFS backend empty'
    exit 0
  fi
  sleep 1
done
exit 1
