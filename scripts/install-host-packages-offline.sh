#!/usr/bin/env bash
# Install a separately prepared, OS-matched host package set without repositories.
set -euo pipefail
umask 077

usage() {
  cat <<'HELP'
用法: install-host-packages-offline.sh --check DIR
      install-host-packages-offline.sh --install DIR

DIR 中须有 HOST-OS.txt、SHA256SUMS 和 packages/*.deb 或 packages/*.rpm。
HOST-OS.txt 依次写发行版 ID、VERSION_ID、uname -m，各占一行。
--check 只核对系统匹配、文件摘要和包格式；--install 只从本地文件安装。
本脚本不会更新软件源、下载软件包或访问外部仓库。
HELP
}

fail() { printf '[FAIL] %s\n' "$*" >&2; exit 1; }
pass() { printf '[PASS] %s\n' "$*"; }

case "${1:-}" in
  --help|-h) usage; exit 0 ;;
  --check|--install) mode="$1" ;;
  *) usage >&2; exit 2 ;;
esac
[[ $# == 2 && -n "$2" ]] || { usage >&2; exit 2; }
[[ "$(uname -s)" == Linux ]] || fail '仅支持目标 Linux 主机。'
[[ -r /etc/os-release ]] || fail '无法读取 /etc/os-release。'
# /etc/os-release is the trusted operating-system file, not package metadata.
. /etc/os-release
[[ -n "${ID:-}" && -n "${VERSION_ID:-}" ]] ||
  fail '/etc/os-release 缺少 ID 或 VERSION_ID。'
os_id="${ID,,}"
os_version="$VERSION_ID"
arch="$(uname -m)"

[[ -d "$2" ]] || fail "系统依赖目录不存在：$2"
pack_dir="$(cd "$2" && pwd -P)"
[[ -s "$pack_dir/HOST-OS.txt" && -s "$pack_dir/SHA256SUMS" ]] ||
  fail '依赖目录缺少 HOST-OS.txt 或 SHA256SUMS。'
mapfile -t pack_os < "$pack_dir/HOST-OS.txt"
[[ ${#pack_os[@]} == 3 ]] || fail 'HOST-OS.txt 必须恰好包含三行。'
[[ "${pack_os[0]}" == "$os_id" &&
   "${pack_os[1]}" == "$os_version" &&
   "${pack_os[2]}" == "$arch" ]] ||
  fail "系统包不匹配：包为 ${pack_os[*]}；本机为 $os_id $os_version $arch。"

case "$os_id" in
  ubuntu|debian) extension=deb; package_tool=dpkg-deb ;;
  rhel|rocky|almalinux|centos|ol) extension=rpm; package_tool=rpm ;;
  *) fail "未支持的系统包格式：$os_id。" ;;
esac
case "$arch" in
  x86_64) deb_arch=amd64 ;;
  aarch64|arm64) deb_arch=arm64 ;;
  *) deb_arch='' ;;
esac
command -v sha256sum >/dev/null 2>&1 || fail '缺少 sha256sum，无法验证离线包。'
command -v "$package_tool" >/dev/null 2>&1 ||
  fail "缺少 $package_tool，无法检查系统包格式。"
shopt -s nullglob
packages=("$pack_dir"/packages/*."$extension")
[[ -n "${packages[0]-}" ]] || fail "没有 packages/*.$extension 文件。"
awk '$2 == "HOST-OS.txt" { n++ } END { exit n == 1 ? 0 : 1 }' \
  "$pack_dir/SHA256SUMS" || fail 'SHA256SUMS 未恰好记录一次 HOST-OS.txt。'
for package in "${packages[@]}"; do
  [[ -f "$package" && ! -L "$package" ]] || fail "不是普通文件：$package"
  basename="${package##*/}"
  [[ "$basename" =~ ^[A-Za-z0-9._+%~-]+$ ]] ||
    fail "系统包文件名含不支持的字符：$basename"
  relative="packages/$basename"
  awk -v file="$relative" '$2 == file { n++ } END { exit n == 1 ? 0 : 1 }' \
    "$pack_dir/SHA256SUMS" || fail "SHA256SUMS 未恰好记录一次 $relative。"
done
(cd "$pack_dir" && sha256sum -c SHA256SUMS) || fail '离线系统包摘要校验失败。'
for package in "${packages[@]}"; do
  if [[ "$extension" == deb ]]; then
    dpkg-deb --info "$package" >/dev/null 2>&1 ||
      fail "DEB 格式不正确：$package"
    package_arch="$(dpkg-deb -f "$package" Architecture)" ||
      fail "无法读取 DEB 架构：$package"
    [[ "$package_arch" == all || "$package_arch" == "$deb_arch" ]] ||
      fail "DEB 架构 $package_arch 与本机 $arch 不匹配：$package"
  else
    rpm -qp "$package" >/dev/null 2>&1 ||
      fail "RPM 格式不正确：$package"
    package_arch="$(rpm -qp --qf '%{ARCH}' "$package")" ||
      fail "无法读取 RPM 架构：$package"
    [[ "$package_arch" == noarch || "$package_arch" == "$arch" ]] ||
      fail "RPM 架构 $package_arch 与本机 $arch 不匹配：$package"
  fi
done
pass "系统包与本机 $os_id $os_version $arch 匹配，${#packages[@]} 个文件校验通过。"

[[ "$mode" == --install ]] || exit 0
[[ "$(id -u)" == 0 ]] || fail '安装系统包需要 root 权限。'
if [[ "$extension" == deb ]]; then
  command -v apt-get >/dev/null 2>&1 || fail '缺少 apt-get。'
  apt_args=(
    -o Dir::Etc::sourcelist=/dev/null
    -o Dir::Etc::sourceparts=-
    --no-download --no-remove --no-install-recommends
  )
  DEBIAN_FRONTEND=noninteractive apt-get "${apt_args[@]}" -s install \
    "${packages[@]}" || fail 'APT 本地依赖模拟失败；补齐依赖后重试。'
  DEBIAN_FRONTEND=noninteractive apt-get "${apt_args[@]}" -y install \
    "${packages[@]}" || fail 'APT 本地安装失败；检查完整依赖集合。'
else
  command -v dnf >/dev/null 2>&1 || fail '缺少 dnf。'
  dnf --noplugins --disablerepo='*' --setopt=install_weak_deps=False \
    -y install "${packages[@]}" ||
    fail 'DNF 本地安装失败；检查完整依赖集合。'
fi
pass '本地系统依赖安装完成；请重新运行主机预检。'
