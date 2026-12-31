# sealos-k8s-addon  从零部署 Kubernetes

**v1.11.0 部署手册 · Ubuntu 与 Rocky 单机、常驻 NFS、双机建群与扩容**

[GitHub 项目](https://github.com/chenzhibin-246/sealos-k8s-addon) · [v1.11.0 分包](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.11.0) · [安装文件 SHA256 清单](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/SHA256SUMS) · [下载 PDF 手册](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos-k8s-addon-v1.11.0-deployment.pdf)

请换成现场私网地址。新机按[第 4 节](#p04)取齐同版入口和四个分包。已有集群可在原 Master [补装本机存储](#local-nfs)或[修复辅助服务](#nfs-recovery)，无需重新部署集群。

- **起步**　[01 选择路线](#p01) · [02 登录云主机](#p02) · [03 主机与网络要求](#p03)
- **准备安装包**　[04 下载脚本与四个分包](#p04) · [05 上传与校验](#p05)
- **A　单机首装**　[06 单机带包预检](#p06) · [07 单机安装](#p07) · [单机与常驻 NFS](#local-nfs) · [NFS 故障修复](#nfs-recovery) · [08 验收与交接](#p08)
- **B　双机首装**　[09 建立初始授权](#p09) · [10 核对指纹并预检](#p10) · [11 正式安装](#p11) · [12 15 阶段验收](#p12) · [13 交接与撤销授权](#p13)
- **C　保留集群加节点**　[14 恢复原集群入口](#p14) · [15 授权和预演](#p15) · [16 加入 Worker 并复核](#p16) · [17 更多节点和 Master](#p17)
- **按需操作**　[18 插件、K9s 与 NFS](#p18) · [19 联网下载与回传](#p19) · [20 自选官方版本](#p20)
- **维护与恢复**　[21 移除 Worker](#p21) · [22 单 Master 卸载或重装](#p22) · [23 双节点重建](#p23) · [24 常见错误处理](#p24) · [25 中断后恢复](#p25)
- **参数手册**　[26 15 个子命令](#p26) · [27 主机、SSH 与预检](#p27) · [28 本地分包与摘要](#p28) · [29 下载与旧完整包](#p29) · [30 扩容和清理](#p30) · [31 验收、工具与帮助](#p31)

<a id="p01"></a>

## 01　起步 · 从零部署 Kubernetes

sealos-k8s-addon 是一套离线部署工具。你只操作 `k8s.py`，它会调用 Sealos 创建 Kubernetes 集群，并安装网络插件、Ingress、指标服务和存储驱动。部署者无需克隆源码或逐个运行 `scripts/`。

### 选一条路线

| 现状 | 用什么 | 执行命令 | 入口 |
|---|---|---|---|
| A · 一台 Ubuntu 22.04 或 Rocky 9.0 新机 | 当前入口和四个分包 | `install` | [单机预检](#p06) |
| A · Ubuntu 或 Rocky 单机同时安装共享存储 | 上述文件和独立数据盘 | `install --data-disk` | [常驻 NFS](#local-nfs) |
| 已有集群，补齐存储 | 当前入口，数据盘或已有共享 | `setup-nfs` | [单独配置存储](#local-nfs) |
| B · 两台新机 | 当前入口和四个分包 | `fresh` | [一次装好两台机器](#p09) |
| C · 已有集群 | 原安装工作目录 | `add-worker　add-master` | [加入 Worker 或 Master](#p14) |

> A、B 先看 [登录](#p02)、[主机条件](#p03) 和 [下载与校验](#p04)，再选一种首装方案。已有集群补存储用 `setup-nfs`，扩容走 C，不重复首装。

### 先把机器和窗口对应起来

| 角色 | 本手册示例 | 在哪儿做什么 |
| --- | --- | --- |
| 操作电脑 | 可联网的 Mac 或 Linux | 下载文件、校验、传输、登录主机。个人云登录私钥始终留在本机。 |
| Master | `192.168.7.10` | 首台控制面。在这里用 root 运行 `k8s.py`。只有一台机器时，它也能运行业务 Pod。 |
| Worker | `192.168.7.20` | 工作节点。双机首装或以后扩容时准备。只需核实系统、主机指纹和 SSH 授权。 |

### 一套文件，选一种安装方式

示例使用 Sealos `5.1.1` 和 Kubernetes `v1.33.6`。先在第 4 节取齐当前单文件入口、四个归档和五份校验文件，再按第 5 节上传、校验。

> **通过标准**　单机以后可以直接增加 Worker，无需清理或重装。扩容后集群 UID 不变，节点数增加，控制面仍只有一台。

> **导航**　[登录与主机要求](#p02)　·　[网络检查](#p03)　·　[命令与参数索引](#p26)　·　[故障排查](#p24)

<a id="p02"></a>

## 02　起步 · 登录云主机，认清当前窗口

从云控制台记录主机名称、私网 IPv4、登录入口和登录用户。所有示例 IP 都要按实际环境替换。终端标签明确写着“操作电脑”“Master”或“Worker”。

### 1　从可信控制台核实机器身份

在云厂商的网页终端分别登录已有的机器。用 root 或有权限的账号执行。单机只查 Master。记下每台机器自己的主机指纹，首次 SSH 连接时逐台比对。

**云控制台 · 每台机器各执行一次**

```bash
hostname
ip -br -4 addr
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

取第二列以 `SHA256:` 开头的整段。机器重装、地址复用或指纹变化时先查原因，不能关闭身份校验。双机安装的 `--host-fingerprint` 只用 Worker 的这一段。

### 2　从操作电脑登录 Master

在终端打开 Bash。示例假设操作电脑经内网或 VPN 能直达，已持有授权的云私钥。改成自己的文件路径和入口。仅当提示的指纹与控制台一致时输入 `yes`。

**操作电脑 · 登录后保留该窗口**

```bash
KEY="$HOME/.ssh/cloud.pem"
M_LOGIN=192.168.7.10
chmod 600 "$KEY" &&
  ssh -i "$KEY" -o IdentitiesOnly=yes \
    -o HostKeyAlgorithms=ssh-ed25519 root@"$M_LOGIN"
```

`-i` 指定个人登录私钥，`-o` 设置 SSH 选项。若云平台只允许普通账号，按授权登录后用 `sudo -i` 切换到 root。节点之间仍须符合下一节的 root 公钥条件。

> **提示**　只有跳板机可达时，先在操作电脑配置可用的 SSH 主机别名。例如通过 `ssh -J jump root@192.168.7.10` 登录，上传用 `scp -J jump …`。跳板机的密钥需单独配置。公网入口、域名或跳板地址只用于登录。

### 3　检查所在位置

**Master · Worker 也要通过控制台核对自己的地址**

```bash
id -u
hostname
hostname -I
```

> **通过标准**　第一行应为 `0`，IP 列表应包含目标私网地址。新开电脑终端用于下载和上传。单机不需要 Worker 的地址、指纹或临时密钥。

<a id="p03"></a>

## 03　起步 · 检查系统、磁盘和内网

准备专用 Linux 主机。对现有集群扩容时，空机标准只适用于新节点。以下命令读取环境，实际能否部署还要看对应路线的脚本预检。

**各台主机 · 用 root 在每台现有主机分别执行**

```bash
. /etc/os-release
printf '%s %s  %s\n' "$ID" "$VERSION_ID" "$(uname -m)"
uname -r
python3 --version
nproc
free -h
df -h /var/lib /var/tmp /opt
swapon --show
cat /etc/machine-id
ip -4 route
ip -6 route show default
```

| 要核对的项目 | 继续部署需要满足的条件 |
| --- | --- |
| 系统和身份 | 单机 Master 支持 Ubuntu 22.04 或 Rocky Linux 9.0。双机首装仍用 Ubuntu 22.04 Master，Worker 选 Ubuntu 22.04 或 Rocky Linux 9.0。均为 x86_64，Python ≥ 3.9，内核 ≥ 5.10，systemd 和 cgroup 可用。名称、IP、machine-id 各自唯一。 |
| 资源和空间 | 每台至少 2 核、系统可见内存 2 GiB，建议 4 GiB 以上。关闭 Swap，校准时间。每台 /var/lib 留至少 10 GiB。另留下载、解包、日志空间。A 和 B 的任务盘至少 5 GiB，分包重建至少 10 GiB，Worker /var/tmp 建议留 5 GiB 以上。 |
| 系统工具 | 需要 Bash、OpenSSH、ip、ss、curl、tar、sha256sum、OpenSSL、iptables、modprobe、findmnt 等。两条路线都需要 nft 和 systemd-run。缺工具时从可信系统介质补齐，分包只覆盖指定依赖。 |
| 空机 | 不能有旧集群、独立容器运行时、占用的集群端口、遗留网卡或未完成任务。检查 overlay、br_netfilter 和 Cilium 内核能力。发现残留先核实归属。 |

### 网络由谁访问谁

- 使用互通的 RFC 1918 私网 IP，避开 Pod 网段 `100.64.0.0/10` 和 Service 网段 `10.96.0.0/22`，检查 DNS、VPN 和多网卡路由。SSH 服务须允许 Master 经自身私网 IP 用 root 公钥自连。脚本会建立专用密钥。
- 只在受信范围按需放行。节点间检查 TCP 22、6443、5000、10250 和 UDP 8472，Master 之间另查 TCP 2379、2380。Ingress 需要 80、443，网络验收还涉及 30080、30443。脚本不会修改云安全组。
- 分包正式安装会临时限制公网出口。可无默认路由，或只有一条 IPv4 默认路由，不能有 IPv6 默认路由。双机验收还要两端 2049 空闲、无 NFS 挂载，Master 支持 nfsd 和命名空间，Worker 允许 SSH 回环反向转发。

> **导航**　单机和双机首装 → [下载同一套文件](#p04)　　已有集群加节点 → [扩容准备](#p14)

<a id="p04"></a>

## 04　准备安装包 · 下载脚本和四个分包

单机和双机使用同一套文件，合计约 1.24 GB。已收到完整交付目录时，直接进入[上传和校验](#p05)。自行准备时，在联网电脑手动下载或执行本节命令。保持原名，不用解压，目标机无需联网安装系统包。

### S1　下载 10 个文件

在电脑新建 `~/sealos-media` 目录，每行下载文件和右侧的校验文件。如果浏览器显示源码，请另存为原文件名。

| 点击下载 | 用途 | 同名校验文件 |
| --- | --- | --- |
| [k8s.py](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py) | v1.11.0 单文件入口，Python 3.9+ | [.sha256](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py.sha256) |
| [sealos_5.1.1_linux_amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos_5.1.1_linux_amd64.tar.gz) | Sealos 二进制程序 | [.sha256](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos_5.1.1_linux_amd64.tar.gz.sha256) |
| [kubernetes-v1.33.6.tar](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/kubernetes-v1.33.6.tar) | 原始 OCI 集群镜像 | [.sha256](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/kubernetes-v1.33.6.tar.sha256) |
| [k8s-addons-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s-addons-amd64.tar.gz) | Helm、四个插件和 K9s | [.sha256](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s-addons-amd64.tar.gz.sha256) |
| [linux-packages-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/linux-packages-amd64.tar.gz) | 26 个 DEB 和 17 个 RPM | [.sha256](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/linux-packages-amd64.tar.gz.sha256) |

> **注意**　从 v1.10.1 升级介质时，保留 Sealos、Kubernetes 和插件三个归档及其校验文件。更新 `k8s.py`、Linux 分包及两份校验文件。若使用 [SHA256SUMS](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/SHA256SUMS)，同时更新总清单。

### 也可以在电脑终端一次下载

**操作电脑 · 已手动下载可跳过。请使用新目录，避免与旧版混放**

```bash
(
  set -eu
  mkdir -m 700 "$HOME/sealos-media"
  cd "$HOME/sealos-media"
  P=chenzhibin-246/sealos-k8s-addon
  URL="https://github.com/$P/releases/download/v1.11.0"
  for f in k8s.py sealos_5.1.1_linux_amd64.tar.gz \
    kubernetes-v1.33.6.tar k8s-addons-amd64.tar.gz \
    linux-packages-amd64.tar.gz
  do
    curl -fL --retry 3 -o "$f" "$URL/$f"
    curl -fL --retry 3 -o "$f.sha256" "$URL/$f.sha256"
  done
)
```

> **提示**　部署机只使用本地离线包，按实际系统及缺失依赖选包。自行制作交付包可查阅[备料说明](https://github.com/chenzhibin-246/sealos-k8s-addon/blob/v1.11.0/DEVELOPMENT.md#jammy-media)。


> **导航**　[下一步　上传和校验](#p05)　·　[双机联网取包](#p19)　·　[自选版本](#p20)

<a id="p05"></a>

## 05　准备安装包 · 上传到 Master 并核对 SHA256

单机和双机都只传到首台 Master。双机首装或以后扩容时，脚本会根据目标机器自动分发所需文件。

### S2　上传 10 个原文件

**Master · 若目录存在先核实归属，不能覆盖其他任务**

```bash
mkdir -m 700 /opt/offline
```

**操作电脑 · 换成实际登录地址和个人私钥路径**

```bash
KEY="$HOME/.ssh/cloud.pem"
M_LOGIN=192.168.7.10
cd "$HOME/sealos-media" &&
  scp -i "$KEY" -o IdentitiesOnly=yes \
    ./k8s.py ./*.tar ./*.tar.gz ./*.sha256 \
    root@"$M_LOGIN":/opt/offline/
```

离线机也可通过获准的介质传输。普通账号上传到本人私有目录后，由授权管理员移到上面的目录。文件与目录由 root 管理，不能用软链接。

### S3　同时核对可信摘要、同名校验文件和内容

**Master · 五行均为 OK 且看到「介质校验通过」才继续**

```bash
D=/opt/offline
ENTRY="$D/k8s.py"
(
  set -e
  cd "$D"
  verify_release_file() {
    if ! test "$(cat "$1.sha256")" = "$2  $1"; then
      echo "请重新核实 $1.sha256"
      exit 1
    fi
    sha256sum -c "$1.sha256"
  }
  verify_release_file k8s.py \
    600665770942c32085d23871ef435ed0a65214e26a27c975fa04b8afceb3e1d8
  verify_release_file sealos_5.1.1_linux_amd64.tar.gz \
    8437466aa34bb54f6de70ca141a891a24f9e6b64fc8e40a85b177682bb312ff2
  verify_release_file kubernetes-v1.33.6.tar \
    c69c8cf81167bdfb77133781bd19acc091bf4ad2bd453ea3bd133273c1c70fca
  verify_release_file k8s-addons-amd64.tar.gz \
    52930e620e6f2e4ef3abc23b790798a9e79b696fe67e6f190797cdf2ed0306eb
  verify_release_file linux-packages-amd64.tar.gz \
    377bb4d32c1f52a659f45374477e07866b3bd4591fa2d3224b93e258a845ee04
  echo '介质校验通过'
)
```

> **注意**　本节只用于第 4 节的固定组合。也可对照 [v1.11.0 发布清单](https://github.com/chenzhibin-246/sealos-k8s-addon/blob/v1.11.0/releases/v1.11.0/SHA256SUMS)。遇到 FAILED、校验文件不符或缺失时停下，不要对损坏的文件重新计算摘要。

> **导航**　选一条继续　[A　只有一台 Master](#p06)　　[B　Master 和 Worker 一起装](#p09)　·　[排错](#p24)

<a id="p06"></a>

## 06　A　单机首装 · 先检查这一台空机和离线包

按第 2～5 节登录、取包并校验。准备一台 Ubuntu 22.04 或 Rocky Linux 9.0 x86_64 专用空机。单机不用填写 Worker 地址、登录私钥或指纹。已有集群可 [补齐常驻存储](#local-nfs) 或 [加入新节点](#p14)。

### A1　确认使用新版入口

**Master · 只改 MASTER 为该机器网卡上的私网 IPv4**

```bash
MASTER=192.168.7.10
D=/opt/offline
ENTRY="$D/k8s.py"
printf '%s\n' "$MASTER" "$ENTRY" "$D"
python3 -I -B "$ENTRY" install --help
```

> **通过标准**　帮助中必须同时看到 `--offline-dir`、`--check-only` 和 `--run-dir`。缺少时先按 [下载表](#p04) 更新入口与同名校验文件，四个分包不用换。不必手动拼装 sealos-kit。

### A2　带着四个分包做一次预检

**Master · 只检查，记下 PRE 目录并看总结果和通过数**

```bash
PRE=/opt/sealos-release/master-pre-$(date +%Y%m%d-%H%M%S)
echo "$PRE"
python3 -I -B -u "$ENTRY" install --master-ip "$MASTER" \
  --offline-dir "$D" --check-only --run-dir "$PRE" &&
  sed -n '3p' "$PRE/report.md" &&
  grep -c '| PASS | 0 |' "$PRE/report.md"
```

`--check-only` 让脚本在安装前结束。也可用 `check --master-ip "$MASTER" --offline-dir "$D"`，两种检查选一种。若单独用裸脚本 `check` 而未指定分包目录，只能检查主机基础条件。

| 检查内容 | 通过后说明什么 |
| --- | --- |
| 主机和系统 | 本机身份、空机状态、系统、磁盘、端口及临时隔离条件符合要求。 |
| 离线介质 | 四个归档与校验文件齐备，Sealos、Kubernetes 和镜像架构匹配，组件与 DEB/RPM 清单有效。 |
| 安装模拟 | 核实实际 Sealos CLI、K9s 归档，模拟 Ubuntu APT 或 Rocky RPM/DNF 事务，按实际 K8s 版本渲染 4 个 Chart。 |

> **通过标准**　应看到总状态 `**PASS**` 和 `6`。预检写报告和日志，清理预检临时目录，未安装集群，未启用出口隔离。正式安装仍会自动执行全部检查。

> **导航**　[下一步　正式安装单机](#p07)　·　[预检失败的处理方法](#p24)

<a id="p07"></a>

## 07　A　单机首装 · 用四个分包一键安装 Master

在同一 Master 的 root Bash 窗口执行。以下为仅安装集群和插件的命令。需要同时部署常驻存储时，先看 [带存储的首装命令](#local-nfs)，只执行一种方案。正式命令本身会再预检。

### A3　执行一次正式安装

**Master · 换成实际私网 IP，记下 RUN 路径**

```bash
MASTER=192.168.7.10
D=/opt/offline
ENTRY="$D/k8s.py"
RUN=/opt/sealos-release/master-$(date +%Y%m%d-%H%M%S)
echo "$RUN"
python3 -I -B -u "$ENTRY" install --master-ip "$MASTER" \
  --offline-dir "$D" --run-dir "$RUN" &&
  echo '单机安装命令成功'
```

接下来等待命令返回。不要并发执行第二次安装，也不要因 SSH 中断就立即重试。可在另一个窗口用实际 RUN 路径查看 `report.md`，进入安装阶段后可查看 `install.log`。

### 这条命令的参数

| 写法 | 作用和填写方法 |
| --- | --- |
| `install` | 建立可扩容的单控制面，初始没有 Worker。Sealos 使用 `--masters`，未启用限制扩容的 `--single`。 |
| `--master-ip` | 必填，取该 Master 的内网地址。本机须允许经该 IP 用 root 公钥 SSH 自连。 |
| `--offline-dir` | 指向第 5 节放原始四包及同名校验文件的目录。只读本地文件，缺包会停止。不能填单个 tar。 |
| `--run-dir` | 可选，全新的绝对路径，不能在输入目录内，禁止软链接，父目录只允许 root 写。省略时在 /opt/sealos-release 下随机创建并打印。 |
| 去掉 `--check-only` | 正式安装。脚本再次检查空机和安装包。失败时不继续后续安装步骤。 |
| `--isolate` | 正式分包安装默认会临时限制公网主动出口，不必写。安装和验收期间保留内网及管理连接应答，收尾后移除本次隔离。 |

> **提示**　安装会按需装系统依赖、设置转发、建立专用 SSH 密钥并启动控制面。Helm、K9s、Cilium、Ingress NGINX、Metrics Server、NFS CSI 随后安装。首台 Master 可以运行业务 Pod。

> **注意**　仅想增加节点时不运行此命令。不要把旧的 PRE 或 RUN 当成新任务路径。既有完整工作目录仍支持原来的 install 用法，见 [旧完整包](#p29)。

> **导航**　[下一步　读报告并保存扩容入口](#p08)　·　[安装中断后检查](#p25)

<a id="rocky-nfs"></a>
<a id="local-nfs"></a>

### A3 可选 · Ubuntu 22.04 和 Rocky Linux 9.0 单机部署 NFS Server 和默认 StorageClass

两种系统使用下方同一套 Bash 命令。脚本识别发行版和架构，按需使用本机离线包。只安装集群和插件时省略存储参数，正式任务为 8 阶段。选择本机共享时增加 `nfs`，正式任务为 9 阶段。双机 `fresh`、`roundtrip` 和单机 `reset/reinstall` 仍要求 Ubuntu 22.04 控制面。

| 主机 | 系统依赖及预演 | RPC 挂载点与单元 |
| --- | --- | --- |
| Ubuntu 22.04 amd64 | 离线 APT 预演基础包和存储依赖。正式安装在本机存储阶段按需安装 [nfs-kernel-server](https://ubuntu.com/server/docs/how-to/networking/install-nfs/)、`xfsprogs`、`psmisc` 和缺少的库 | `/run/rpc_pipefs` · `run-rpc_pipefs.mount` |
| Rocky Linux 9.0 x86_64 | RPM 验签、DNF 离线预演，使用原有的 `nfs-utils` 流程。主机需有 `xfsprogs` 和 `psmisc` | `/var/lib/nfs/rpc_pipefs` · `var-lib-nfs-rpc_pipefs.mount` |

Ubuntu 的首装预演见任务目录 `ubuntu-nfs-check.log`。APT 使用本地文件、禁用源和下载。已有包版本冲突或离线依赖不全时，核对日志和第 5 节摘要。安装服务包时脚本会临时阻止 NFS 提前启动，安装完检查主服务仍未启动且 2049 空闲。若机器已有 `/usr/sbin/policy-rc.d` 且需要安装服务包，脚本会停下。请管理员按现有策略预装服务包并保持服务未启动，保留原策略。缺少磁盘工具时，脚本先验证相应 DEB 可安装，实际格式化前再执行完整的占用检查和 XFS 试运行。

**遇到 NOKEY 350d275d** 时，单机预检核对系统自带公钥的归属、完整性和 [Rocky 9 完整指纹](https://rockylinux.org/resources/gpg-key-info)，只用临时密钥库验签，并在系统 RPM 清单副本中模拟事务。经授权正式安装时才重新核验、导入发行公钥并执行离线 DNF 测试事务。需要 GnuPG、SQLite 格式的 RPM 数据库。指纹、签名或已安装包版本不符时停止。不要关闭签名检查。

**要提供共享存储**时，按下表选择一条路线。只有本机部署模式会准备数据盘。所有参数都在同一台 Master 上输入。

| 场景 | 子命令 | 会做什么 |
| --- | --- | --- |
| Ubuntu 22.04 或 Rocky 9.0 空机与空数据盘 | `install --offline-dir` 加 `--data-disk` | 先检查系统、磁盘和介质。集群验收通过后准备 XFS、NFSv4 和默认存储类 |
| 本项目的 Ubuntu 22.04 或 Rocky 9.0 单节点集群 | `setup-nfs --data-disk` | 保留集群。可补齐服务或复验完全匹配的配置 |
| 已有私网 NFSv4 共享 | `setup-nfs --external-nfs` 或单机首装加 `--external-nfs` | 只接入共享。不登录远端，不操作磁盘、NFS 服务和共享根目录权限 |

#### 1　准备本机数据盘

在云控制台核对单独挂载的业务数据盘，记录容量、序列号或 WWN 和主机私网 IP。下例用 `/dev/vdb`。盘符随环境变化，不能仅凭盘符或大小决定是否初始化。

```bash
lsblk -b -o NAME,TYPE,SIZE,SERIAL,WWN,FSTYPE,UUID,MOUNTPOINTS
findmnt -no SOURCE /
ip -br -4 addr
wipefs --no-act --output DEVICE,OFFSET,TYPE,UUID,LABEL /dev/vdb
```

- 确认主机具备 `util-linux`、`udevadm`、`systemd-escape`、内核 NFS 服务端和 XFS 支持。已有集群补装时还需健康的 NFS CSI 控制器和节点插件、NFS 客户端与 `rpcinfo`。Rocky 已有集群需已安装 `nfs-utils`。
- 支持独立可写整盘。检查挂载、分区、下级设备、swap、fstab、文件系统签名和抽样数据。抽样无法证明全盘为空，必须独立确认没有要保留的数据。没有可靠序列号或 WWN 时停止。
- 路径要使用专用的绝对路径。父目录可由脚本创建。已有父目录必须归 root 所有、权限 0700。禁止软链接、系统目录和非空的未挂载目录。已准备的 XFS 需按 UUID 写入 fstab 并已挂在指定目录，初次导出前必须为空。
- 本地服务地址必须是网卡上实际配置的私网 IPv4。仅授权本节点路由的来源 IP，开启 `root_squash`，不修改云安全组。与其他导出或已有 2049 监听冲突时停止。

#### 2　设置参数，先预检再安装

下列示例使用 Bash 数组。新节点从原始分包目录运行。已装集群优先使用本版正式任务的 `sealos-kit/k8s.py`。历史集群请保留原工作目录和清单，按[现有集群修复步骤](#nfs-recovery)在独立目录使用新版入口。Ubuntu 补装服务包或磁盘工具时，将第 4 节的新版 Linux 分包和同名 `.sha256` 放在入口旁。

```bash
MASTER=192.168.7.10
D=/opt/offline
ENTRY="$D/k8s.py"
DISK=/dev/vdb
SHARE=/data/nfs-data/k8s_data
SERVER="$MASTER"
NFS=(--master-ip "$MASTER" --data-disk "$DISK" --nfs-mount-path "$SHARE"
     --nfs-server-ip "$SERVER" --storage-class nfs-client)
```

**空机首装和已有集群二选一**。先选定 `CMD`，后续预检和正式操作保持同一组参数。

```bash
# 空机首装
CMD=(install --offline-dir "$D")

# 已有集群时改为执行下面这一行，取消行首的 # 号
# CMD=(setup-nfs)

python3 -I -B -u "$ENTRY" "${CMD[@]}" "${NFS[@]}" --check-only
```

**新盘初始化会创建 XFS。** 仅在预检通过、盘符和序列号均与独立核实的空盘相符时，运行下面两行。不要用自动取值的命令代替对序列号的核实。

```bash
read -r -p '已确认可以初始化的磁盘序列号或 WWN ' SERIAL
python3 -I -B -u "$ENTRY" "${CMD[@]}" "${NFS[@]}" --format-empty-disk "$SERIAL"
```

**复用已按 UUID 挂载的 XFS** 时，跳过上面的初始化命令，只运行这一行。

```bash
python3 -I -B -u "$ENTRY" "${CMD[@]}" "${NFS[@]}"
```

| 参数 | 作用 |
| --- | --- |
| `--data-disk` | 选择本地数据盘，支持整盘路径和 `/dev/disk/by-id/` 稳定链接 |
| `--nfs-mount-path` 或 `--mount-path` | 挂载点和共享路径，默认 `/data/nfs-data/k8s_data`。外部模式必填 |
| `--nfs-server-ip` 或 `--nfs-server` | 本地默认使用 `--master-ip`。外部模式必填，地址要在私网内 |
| `--storage-class` | 默认 `nfs-client`。已有其他默认类、同名配置不一致或可能接管未绑定 PVC 时停止 |
| `--format-empty-disk SERIAL` | 仅用于已核实的空盘，已有文件系统不会重新格式化 |
| `--check-only` | 预检，不格式化、不挂载、不启服务、不创建存储类。`setup-nfs` 也接受 `--plan` |
| `--verify-rw` | 仅用于 `setup-nfs` 本地模式，对已有匹配配置创建临时 PVC 复验，与预检互斥 |
| `--restart-nfs-if-idle` | 仅在已有本地托管服务缺失内核跟踪管道时使用。须先安排维护，详见[修复步骤](#nfs-recovery) |

#### 3　查看结果与复验

带存储的单机首装应有 9 个阶段全部通过，`nfs` 在 `verify` 之后、`cleanup` 之前。记下程序打印的正式任务目录并将其设为 `RUN`，用于[第 8 节验收](#p08)。已有集群仅补存储时，直接检查下列结果。

```bash
findmnt -M "$SHARE" -o SOURCE,UUID,FSTYPE,TARGET
df -hT "$SHARE"
systemctl is-enabled nfs-server
systemctl is-active nfs-server nfs-idmapd nfsdcld
findmnt -t rpc_pipefs
rpcinfo -n 2049 -t "$SERVER" 100003 4
exportfs -v
kubectl get sc
kubectl get csidriver nfs.csi.k8s.io
python3 -I -B -u "$ENTRY" setup-nfs "${NFS[@]}" --verify-rw
```

本机使用 `/etc/exports.d/k8s-data.exports` 和 `/etc/nfs.conf.d/90-k8s-server.conf`。NFS 服务通过 systemd 检查挂载点与 UUID，并限制传统 mountd 网络监听。脚本只在需要时备份并更新 fstab 和 Rocky 中的 `rdma=y`。服务启动时必须能使用对应私网地址。配置完全匹配时，重复执行不会格式化、重启服务或替换存储类。

本地首次创建存储类和执行 `--verify-rw` 时，程序创建一个未填写 `storageClassName` 的 32 MiB RWX PVC。确认自动绑定后，UID 10001 的 Pod 写入随机标记，检查宿主机落盘。删除写入 Pod 并等到挂载消失后，UID 10002 的新 Pod 以只读方式重挂。脚本核对两个 Pod 的实际共享路径、NFSv4.1 及 rw/ro 模式。删除 PVC 后确认 PV 回收、原目录消失，在 `archived-pvc-*` 中复核标记和摘要，再清理本测试目录。正式业务 PVC 可省略存储类，也可填写 `storageClassName: nfs-client`。

- 本地配置的 CSI 挂载权限为 `0777`，供不同 UID 的容器写入。上级目录仅允许 root 访问。业务文件权限仍由应用管理。
- 默认 `reclaimPolicy: Delete` 回收 PV 对象，`onDelete: archive` 把业务数据保留在 `archived-pvc-*`。归档与原数据共享一块盘，需要独立备份和容量管理。扩容更新申请值，不提供每个 PVC 的独立硬配额。
- 若 `nfs` 阶段失败，先检查报告、`nfs.log`、`storageclass.json`、`findmnt`、`journalctl -u nfs-server`、`exportfs -v` 和 `kubectl get sc,pv,pvc -A`。已生成 XFS 但未挂载时，先核对 UUID 和 fstab，恢复正确挂载，再用 `setup-nfs --check-only` 和 `setup-nfs --verify-rw` 继续。不要重新首装或再次格式化。原始报告保留首次任务的实际结果。
- 已有常驻共享或业务时，后续加 Worker 使用 `add-worker --basic`，跳过需要空闲 2049 端口的临时 NFS 流程。请先评估并按需放行新节点的私网地址和 TCP 2049，再验证新节点的卷挂载。当前单机配置不会自动扩大访问范围。

<a id="nfs-recovery"></a>

#### 4　修复已有 Ubuntu 或 Rocky 单机的 NFS 辅助服务

如果 `nfs-server` 显示 active，但 `nfs-idmapd` 或 `nfsdcld` 启动失败，先检查对应发行版的 `rpc_pipefs` 挂载。这是内核 RPC 文件系统，和 XFS 数据盘是两个挂载点。重新安装软件包后，`rpc_pipefs.target` 可能仍为 active，而挂载已经消失。仅重启辅助进程也可能留下未连接的客户端跟踪管道。

**先诊断。** 在原 Master 的 root Bash 中执行。将第 4 节的本版脚本和脚本校验文件放进独立的 root 私有目录，例如 `/opt/nfs-repair`，按第 5 节核对脚本摘要。请换成实际私网地址、设备、路径和存储类。保留现有安装目录，勿传 `--format-empty-disk`。

```bash
MASTER=192.168.7.10
ENTRY=/opt/nfs-repair/k8s.py
NFS=(--master-ip "$MASTER" --data-disk /dev/vdb
     --nfs-mount-path /data/nfs-data/k8s_data
     --nfs-server-ip "$MASTER" --storage-class nfs-client)
systemctl --failed --no-pager
RPC=/var/lib/nfs/rpc_pipefs
if [ "$(. /etc/os-release && printf '%s' "$ID")" = ubuntu ]; then RPC=/run/rpc_pipefs; fi
findmnt -M "$RPC"
journalctl -b -u nfs-idmapd -u nfsdcld -u nfs-server -n 30 --no-pager
(cd /opt/nfs-repair && sha256sum -c k8s.py.sha256) &&
  python3 -I -B -u "$ENTRY" setup-nfs "${NFS[@]}" --check-only
```

预检只列出待启动的依赖，不启动服务。校验或预检失败时先停止。确认计划后运行下方命令。它会按需恢复真实的 RPC 挂载和两个静态辅助单元，默认不会重启运行中的 NFS 主服务。不要手工创建 `nfsd/cld`，也不要用 `reset-failed` 代替修复。

```bash
python3 -I -B -u "$ENTRY" setup-nfs "${NFS[@]}" --verify-rw
```

| 复验输出 | 下一步 |
| --- | --- |
| 管道和辅助服务通过，读写、重挂及归档一致 | 直接执行本节末的 `verify`，跳过所有重启步骤。 |
| 仍缺少 `nfsd/cld` | 先查客户端和卷，确认维护窗口后再评估下面的空闲重启。 |
| 挂载冲突、已有其他导出或跟踪进程未持有管道 | 保留日志并检查实际配置。不要重复格式化、强制卸载或反复重启。 |

**仅在仍提示缺少 `nfsd/cld` 时考虑以下步骤。** 内核在启动 NFSD 时选择跟踪方式。两个守护进程都运行时，仍需确认 `nfsdcld` 持有当前管道。若没有这条通道，普通验收会停止。先安排维护窗口并暂停新的供卷和挂载请求，再预演可能中断 NFS 的操作。

```bash
python3 -I -B -u "$ENTRY" setup-nfs "${NFS[@]}" \
  --restart-nfs-if-idle --check-only
```

只有受管的单机、磁盘、导出及默认存储类均匹配，且集群无 PV/PVC、共享目录为空、无 NFSv4 客户端、本机 NFS 挂载或已建立的 TCP 2049 连接时，才能执行。任何检查失败请保留现场，禁止删除业务卷、归档或目录来绕过保护。预演不能锁住外部客户端。已有业务请按现场维护方案处理。

**确认可以短暂中断该空闲服务后**，用以下命令再次检查。仅当管道仍然缺失时才会对 `nfs-server` 执行一次 `try-restart`。健康环境重复执行会跳过重启。此选项与 `--external-nfs`、`--format-empty-disk` 互斥。

```bash
python3 -I -B -u "$ENTRY" setup-nfs "${NFS[@]}" \
  --restart-nfs-if-idle --verify-rw
```

**验收。** 确认下面各项通过。普通 `verify` 在发现项目的本地 NFS 挂载保护配置后，检查主服务、RPC 文件系统、辅助进程、管道及 2049 上的 NFSv4 RPC 响应，不修复服务或创建 PVC。实际读写和归档看上一步 `--verify-rw` 的输出。外部共享仍由管理员单独验收。

```bash
findmnt -M "$RPC" -t rpc_pipefs
for u in nfs-server nfs-idmapd nfsdcld; do
  systemctl is-active "$u" || break
done
test -p "$RPC/nfsd/cld"
python3 -I -B -u "$ENTRY" verify --master-ip "$MASTER"
```

#### 5　接入现成 NFS 共享

仅当外部 NFSv4.1 服务已经可用时采用此方式。下例在已有集群使用已校验的本版脚本。安装器检查 TCP 2049 和存储类，不改动外部主机。共享路径是否有实际读写权限需另验。

```bash
ENTRY=/opt/offline/k8s.py
EXT=(--master-ip 192.168.7.10 --external-nfs --nfs-server-ip 192.168.7.30
     --nfs-mount-path /exports/k8s --storage-class nfs-client)
python3 -I -B -u "$ENTRY" setup-nfs "${EXT[@]}" --check-only &&
  python3 -I -B -u "$ENTRY" setup-nfs "${EXT[@]}"
```

外部模式不能传入数据盘或格式化参数。用专用测试共享执行 [第 18 节](#p18) 的读写检查。该检查会创建并回收独立的临时存储类。

<a id="p08"></a>

## 08　A　单机首装 · 验收单机，记下以后的扩容入口

常规单机首装共 8 个阶段。选配常驻 NFS 或外部共享时共 9 个阶段。没有 Worker，验收无须等待第二台主机。

### A4　看正式报告和节点状态

**Master · 在刚打印的 RUN 下查看，用实际路径替代丢失的变量**

```bash
sed -n '3p' "$RUN/report.md"
grep -c '| PASS | 0 |' "$RUN/report.md"
grep -E '新集群 UID|首装网络请求|只读视图|维护入口|出口恢复' \
  "$RUN/report.md"
export KUBECONFIG=/etc/kubernetes/admin.conf
kubectl get nodes -o wide
kubectl get pods -A
helm list -A
```

| 阶段 | 验收关注点 |
| --- | --- |
| 01 preflight、02 hosts | 空机与本机身份、主机资源和网络条件。 |
| 03 archive、04 integrity | 归档、镜像与版本，组件、两套系统依赖和工作目录完整性。 |
| 05 dependencies | 离线依赖模拟和四个 Chart 渲染。预检到这里后直接执行 cleanup。 |
| 06 install | 控制面、组件安装及首轮网络请求，应为 6/6。 |
| 07 verify | 复查同一集群、节点、组件、版本、K9s 只读节点及 Pod 视图、扩容密钥和隔离状态。 |
| 08 nfs（选配） | 创建或复用存储类。本地检查 RPC 挂载、两个辅助进程、内核跟踪和 NFSv4 响应。首次创建时还验证 PVC 写入、卸载、只读重挂与归档。 |
| 08 或 09 cleanup | 保留工作目录。还要确认总结果通过，并查到出口恢复记录。 |

> **通过标准**　命令成功，总状态 `**PASS**`，通过数为 `8`（仅底座）或 `9`（含存储），仅一台 Ready 的 control-plane。未选配共享时只检查 NFS CSI 驱动和注册。另有专用共享可按 [第 18 节](#p18) 检查读写。

**Ubuntu 离线日志判读**　APT 预演将软件源指向空配置，可能出现 `/etc/apt/-/` 或 `/dev/null` 读取提示。服务包安装时出现 `policy-rc.d returned 101` 表示暂缓自动启动。请同时核对事务退出码、`dpkg --audit`、`nfs.log` 和实际 RPC 响应。若出现依赖冲突或服务安装失败，先按日志排查，不要开启在线源强装。

公网隔离期间，系统自己的定时更新可能失败。用 `systemctl --failed` 与安装前对照，先确认 `egress.log` 中的出口恢复记录，再按现场策略处理。长期离线环境无需为 Kubernetes 打开外网。

### A5　保存维护入口，验证能再次使用

**Master · 今后验收和扩容都使用这个 APP**

```bash
APP="$RUN/sealos-kit/k8s.py"
printf '%s\n' "$RUN" "$APP"
test -f "$RUN/sealos-kit/official.lock" &&
  python3 -I -B -u "$APP" verify --master-ip "$MASTER" --k9s-ui
```

> **注意**　保存整个 RUN、原四包、集群 UID 和专用部署密钥。不要移动 sealos-kit 下的单个文件。到这里单机部署完成。以后增加节点直接走 C，单 Master 加 Worker 后控制面仍然只有一台。

> **导航**　[从单机扩容](#p14)　·　[增加 Master](#p17)　·　[日常验收](#p18)

<a id="p09"></a>

## 09　B　双机首装 · 让 Master 能首次登录 Worker

先完成第 2～5 节。本节为新 Worker 准备一次初始授权。已有 root 专用初始私钥且确定能登录目标时，可跳至下一节，把 BOOT 改为它的绝对路径。个人云主机私钥不用上传。

### B1　在 Master 新建临时密钥

**Master · 文件已存在就先停下确认归属，不要覆盖**

```bash
BOOT=/root/.ssh/sealos-first
install -d -m 700 /root/.ssh
test ! -e "$BOOT" && test ! -e "$BOOT.pub" &&
test ! -L "$BOOT" && test ! -L "$BOOT.pub" &&
  ssh-keygen -q -t ed25519 -N '' -C sealos-first -f "$BOOT" &&
  ssh-keygen -lf "$BOOT.pub" && cat "$BOOT.pub"
```

`sealos-first` 是自选名称。`-C` 写备注，`-f` 指定路径，`-N ''` 让这把临时密钥可在无人值守时使用。只复制从 `ssh-ed25519` 开始、到 `sealos-first` 结束的一整行公钥。上一行显示这把临时公钥的指纹。

### B2　在 Worker 只授权该 Master

通过云控制台进入 Worker 的 root Bash。先执行下面一行，出现提示后粘贴刚复制的公钥，回车。不要将提示符或私钥粘进去。

**Worker · 执行后等提示，一个窗口一次只粘贴一行**

```bash
read -r -p '粘贴临时公钥并回车 > ' PUB
```

**Worker · 和 B1 输出的临时公钥指纹逐字比对**

```bash
printf '%s\n' "$PUB" | ssh-keygen -lf -
```

两边指纹相同才执行下一段。把 `MASTER` 改成 Master 到达 Worker 时使用的内网源地址。仅添加一条限来源、4 小时后到期的临时授权。原云登录方式应已配置，不能覆盖原授权文件。

**Worker · 返回「授权已追加」才继续，保留本窗口**

```bash
MASTER=192.168.7.10
F=/root/.ssh/authorized_keys
T=$(date -d '+4 hours' +%Y%m%d%H%M%S) &&
test -s "$F" && test ! -L "$F" && test "$(stat -c %u "$F")" = 0 &&
  [[ $PUB =~ ^ssh-ed25519\ [A-Za-z0-9+/]{68}\ sealos-first$ ]] &&
  ! grep -q ' sealos-first$' "$F" &&
  printf '\nfrom="%s",restrict,expiry-time="%s" %s\n' \
    "$MASTER" "$T" "$PUB" >> "$F" &&
  echo '授权已追加'
```

> **通过标准**　保留两个窗口。`restrict` 限制这把临时密钥的转发等能力。正式安装会建立独立部署密钥。个人云登录权限、初始授权和正式授权要分别管理。

> **导航**　[下一步　主机指纹和预检](#p10)　·　[授权失败或文件不存在](#p24)

<a id="p10"></a>

## 10　B　双机首装 · 先查两台空机和四个分包

仍在原来的两个终端中操作。遇到提示时只输入值，不加引号。预检成功后再单独执行正式安装。若使用联网备料，自 B3 转至 [自动下载](#p19)。

### B3　核实 Worker 服务器的指纹

**Worker 可信控制台 · 取第二列 SHA256 开头的完整字符串**

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

**Master · 粘贴 B3 中的主机指纹**

```bash
read -r -p 'Worker 主机的 SHA256 指纹 > ' FP
```

> **注意**　`FP` 验证登录的是哪台机器。`BOOT` 证明来访者有权限。不能用第 9 节生成的临时公钥指纹、云密钥指纹或压缩包摘要替代主机指纹。

### B4　在 Master 设置现场值

**Master · 核对两个私网 IP、入口、分包目录和初始私钥**

```bash
MASTER=192.168.7.10
WORKER=192.168.7.20
ENTRY=/opt/offline/k8s.py
D=/opt/offline
BOOT=/root/.ssh/sealos-first
printf '%s\n' "$MASTER" "$WORKER" "$ENTRY" "$D" "$BOOT" "$FP"
```

`ENTRY` 是已通过校验的单文件入口。`D` 是目录，不能填某个 tar 文件。`BOOT` 指向 Master 上 root 独占、没有口令的初始私钥，权限 600 或 400，路径不带 `.pub`。

### B5　执行带包预检

**Master · 执行一次，记录打印的 PRE 路径**

```bash
PRE=/opt/sealos-release/pre-$(date +%Y%m%d-%H%M%S)
echo "$PRE"
python3 -I -B -u "$ENTRY" fresh --check-only \
  --master-ip "$MASTER" --worker-ip "$WORKER" \
  --bootstrap-key "$BOOT" --host-fingerprint "$FP" \
  --offline-dir "$D" --run-dir "$PRE" &&
  sed -n '3p' "$PRE/report.md" &&
  grep -c '| PASS | 0 |' "$PRE/report.md"
```

> **通过标准**　结果应为总状态 `**PASS**` 和数字 `6`。脚本检查主机、归档、完整性及依赖，最后清理暂存。不会安装、不持久导入 Rocky 公钥、不启用公网隔离。只删去 `--offline-dir "$D"` 会变成主机预检，只有 3 项，仍需补做带包预检。

> **导航**　[六项通过后正式安装](#p11)　·　[出现 FAIL、NOKEY 或没有总结果](#p24)

<a id="p11"></a>

## 11　B　双机首装 · 正式安装两台节点

接着使用 B5 的 Master 窗口。预检完成后不要切换文件、IP、密钥或主机。只有在刚才的 6 项预检全通过时，才执行下方命令。

### B6　启动离线首装

**Master · 记下第一行的 RUN 路径，等待脚本返回**

```bash
RUN=/opt/sealos-release/fresh-$(date +%Y%m%d-%H%M%S)
echo "$RUN"
sed -n '3p' "$PRE/report.md" | grep -qF '**PASS**' &&
test "$(grep -c '| PASS | 0 |' "$PRE/report.md")" = 6 &&
python3 -I -B -u "$ENTRY" fresh \
  --master-ip "$MASTER" --worker-ip "$WORKER" \
  --bootstrap-key "$BOOT" --host-fingerprint "$FP" \
  --offline-dir "$D" --isolate --run-dir "$RUN" &&
  echo '正式安装命令成功'
```

如果只打印路径就返回，先核对 `PRE`、报告和阶段数。不要去掉检查条件重试。正式操作会更改系统依赖、转发、部署授权和集群配置。不要让电脑休眠、关闭 SSH 窗口或并发执行第二次安装。

### 对照上一段命令读参数

| 参数或变化 | 该怎样使用 |
| --- | --- |
| `fresh` | 空机首装。只传一台 Master 会缺少必填的 Worker。已有集群加机器使用 `add-worker`。 |
| `--master-ip`、`--worker-ip` | 分别指定本机和对端的私网 IP，必须不同，并和两台网卡的地址一致。 |
| `--bootstrap-key`、`--host-fingerprint` | 分别填初始私钥路径和 Worker 主机指纹。脚本会先验证目标身份，再经 SSH 操作。 |
| `--offline-dir` | 在 Master 上扫描这一个目录。文件缺失会停止，不会回退联网下载。 |
| 去掉 `--check-only` | 从预检切换为正式执行。安装前依然自动复查，无需另跑其他 Python 脚本。 |
| `--isolate` | 明确限制两端公网主动出口。两种分包正式首装均默认启用。内网及管理连接应答保留，私网代理不在隔离范围内。 |
| `--run-dir` | 必须是全新绝对路径，父目录仅 root 可写，不用软链接。预检和安装不能共用。省略后在 /opt/sealos-release 下随机新建。 |

> **提示**　若断线，先按 [中断恢复](#p25) 查看任务状态。安装中断后，已经写入的配置或授权不会自动全部撤销。不要直接重跑 fresh。

> **导航**　[查看 15 阶段及验收结果](#p12)　·　[查完整参数表](#p26)

<a id="p12"></a>

## 12　B　双机首装 · 15 个阶段怎样算通过

程序自动推进，下面是读报告的顺序。`plan` 是其中一个阶段名。部署者不需要运行 15 条命令，也不要给 fresh 加 `--plan`。

| 阶段 | 自动执行的检查和操作 |
| --- | --- |
| 01　`preflight` | 核对两台空机的 IP、名称、machine-id 和角色，拒绝覆盖旧环境。 |
| 02　`hosts` | 检查系统、资源、内核、SSH、端口和 NFS 测试条件。 |
| 03　`archive` | 定位归档，检查文件类型、来源和 SHA256，整理任务专用工作目录。 |
| 04　`integrity` | 核验入口、CLI、镜像层、Chart、K9s、Linux 依赖和 NFS 工具。 |
| 05　`dependencies` | 检查兼容性，在两端模拟离线依赖安装，识别缺失软件包。 |
| 06　`install` | 建立首个可扩容的控制面并安装插件，记录新集群 UID。 |
| 07　`trust` | 用正式部署密钥确认对 Worker 的访问，核对主机身份。 |
| 08　`plan` | 预演将这台 Worker 加入当前集群，不要求部署者手工介入。 |
| 09　`add-worker` | 离线导入镜像，加入 Worker，核对证书、节点角色和运行状态。 |
| 10　`check` | 复查集群、节点身份及原始目标地址，确认两台机器都已加入。 |
| 11　`verify` | 验证 K9s 视图、跨节点 Pod、DNS、Ingress 和 NodePort。 |
| 12　`components` | 核查控制面、etcd、网络及存储插件、运行中镜像和实时指标。 |
| 13　`nfs` | 动态创建测试卷，由 Master 写入，Worker 重挂读回，验证卷回收。 |
| 14　`health` | 复核节点、Pod、事件、Ingress、lvscare 和重启情况。 |
| 15　`cleanup` | 清理临时目录和验收工具，保留报告。最终还须验证出口恢复。 |

### B7　看总结果、阶段数和真实节点

**Master · 应显示总状态 PASS、15、关键验收记录和两台节点**

```bash
sed -n '3p' "$RUN/report.md"
grep -c '| PASS | 0 |' "$RUN/report.md"
grep -E '新集群 UID|K9s|NFS CSI|出口恢复' "$RUN/report.md"
export KUBECONFIG=/etc/kubernetes/admin.conf
kubectl get nodes -o wide
kubectl get pods -A
```

> **通过标准**　要求脚本成功退出、总结果 PASS、15 项结果均为 PASS 且退出码为 0、两个地址均 Ready。核实 K9s 能看到节点和 Pod，NFS CSI 完成写入、异机重挂读取及回收，并已恢复出口。只看到 cleanup PASS 不够。

> **提示**　临时 NFS 服务用于验收驱动，测试会回收。业务使用永久卷还要单独准备 NFS 服务、共享路径、权限和 StorageClass。

> **导航**　[保存工作目录并回收临时授权](#p13)　·　[查看具体组件](#p18)　·　[阶段失败](#p25)

<a id="p13"></a>

## 13　B　双机首装 · 留好维护入口，撤销初始授权

先核对 15 项结果，再检查 Master 的正式部署密钥已经可以登录。第 9 节使用现成密钥的部署者只执行 B8，原有密钥按照所属单位的管理规则处理。

### B8　记录以后用哪个目录

**Master · 保留下面打印的实际路径和整套目录**

```bash
APP="$RUN/sealos-kit/k8s.py"
printf '%s\n' "$RUN" "$APP"
test -f "$RUN/sealos-kit/official.lock" && test -f "$APP" &&
  ssh -i /root/.ssh/id_sealos-install -o IdentitiesOnly=yes \
    -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentityAgent=none \
    root@"$WORKER" 'echo 正式部署密钥可用'
```

| 交付时留什么 | 用途 |
| --- | --- |
| `report.md`、`state.json` | 分别供人看和程序读取。记录总结果、阶段、耗时及退出码。 |
| `manifest.json`、`hosts.log`、`egress.log` 及阶段日志 | 核查介质、两台主机和本轮隔离。联网备料时还应保留实际 media 目录。 |
| `sealos-kit/` 和 `official.lock` | 继续验收、加节点或维护。不要只复制其中的 k8s.py。原四包和可信清单也要保留。 |

### B9　只收回本手册创建的临时授权

确认 B8 成功、两端原有云登录可用，在 Worker 原窗口执行。只匹配第 9 节的完整授权行。缺变量、有重复或内容变化就停止，先核对公钥。

**Worker · 仅处理本次新建的 sealos-first 授权**

```bash
F=/root/.ssh/authorized_keys
LINE="from=\"$MASTER\",restrict,expiry-time=\"$T\" $PUB"
if test -n "$PUB" && test -n "$T" && test ! -L "$F" &&
   test "$(grep -Fxc "$LINE" "$F")" = 1; then
  N=$(grep -nFx "$LINE" "$F" | cut -d: -f1)
  [[ $N =~ ^[1-9][0-9]*$ ]] && test "$(sed -n "$N"p "$F")" = "$LINE" &&
    sed -i "$N"d "$F" &&
    awk -v key="$PUB" 'index($0,key){n++} END{print n+0}' "$F"
else
  echo '未改动，请核对原始临时授权'
fi
```

**Master · 仅当 Worker 返回 0 且这是本次临时密钥时执行**

```bash
test "$BOOT" = /root/.ssh/sealos-first &&
  grep -q ' sealos-first$' "$BOOT.pub" && rm -- "$BOOT" "$BOOT.pub"
```

> **通过标准**　双机安装结束。保存实际 RUN、两台 IP 和集群 UID。不要删除 id_sealos-install、管理配置或已记录的主机信任。日志和报告含内网信息，仅交付给授权人员。

> **导航**　[日常检查](#p18)　·　[以后增加节点](#p14)

<a id="p14"></a>

## 14　C　保留集群加节点 · 从现有 Master 开始，不重装

已有一台 Master，今天新到一台 Worker。使用原集群工作目录里的 `k8s.py add-worker` 即可。原控制面和原有节点保留，不调用 fresh、reset 或 roundtrip。

### C1　重新登录首台 Master，恢复工作路径

按 [登录步骤](#p02) 进入原 Master 的 root Bash。单机和双机分包首装后的操作相同。找出原正式报告中的“任务目录”，例如 `/opt/sealos-release/master-20261226-100000`，按实际值输入。

**Master · 只输入正式任务的 RUN 绝对路径，不要附加 sealos-kit**

```bash
read -r -p '原正式安装的 RUN 目录 > ' RUN
```

**Master · 填写原首台 Master 及新节点的私网地址**

```bash
MASTER=192.168.7.10
WORKER=192.168.7.20
APP="$RUN/sealos-kit/k8s.py"
test -f "$RUN/sealos-kit/official.lock" && test -f "$APP" &&
  grep -E '新集群 UID|任务目录' "$RUN/report.md"
```

原来已有 .20 时，将 WORKER 改为新地址，例如 `192.168.7.21`。核对正式报告的“新集群 UID”和下方现值，不能选择预检目录。旧完整包安装的集群另用原目录里的 APP。用第 23 节的 `--single-then-expand` 完成重建时，这里应填该任务内的 `single` 目录。不要从只放四个归档的下载目录扩容。

### C2　先确认原集群健康，记下 UID 和节点数

**Master · 检查当前成员和实际 UID**

```bash
export KUBECONFIG=/etc/kubernetes/admin.conf
test -f "$APP" && test -f /root/.ssh/id_sealos-install &&
  python3 -I -B -u "$APP" verify --master-ip "$MASTER" &&
  kubectl get nodes -o wide
kubectl get ns kube-system -o jsonpath='{.metadata.uid}{"\n"}'
kubectl get nodes -o name | wc -l
```

> **通过标准**　先记录最后两行的集群 UID 和节点数。原节点都应 Ready，新 IP 不能在表中。原来只有一台时节点数是 1，加入一台后应为 2。不要在安装、重置或上一次加入任务未完成时并发操作。

### C3　检查新机器

在新节点执行 [系统检查](#p03)。请保留原集群和业务的可恢复备份。主机名、machine-id 和 IP 均不能与现有节点重复。确认新机能访问首台 Master 的 6443 和 5000，Master 能经内网 SSH 登录新机。新机不必预装 Sealos、Kubernetes 或 containerd。

> **导航**　[下一步　配置 SSH 并预演](#p15)　·　[原工作目录或密钥丢失](#p25)

<a id="p15"></a>

## 15　C　保留集群加节点 · 给新 Worker 授权并先做预演

推荐先建立正式部署密钥信任，再执行预演。已经建立信任的机器可以跳到 C5。只有初始私钥、希望脚本自动建立信任时，改用下一节的备选方式。

### C4　从原 Master 复制部署公钥，核对后授权

**Master · 只复制 ssh-ed25519 开头的公钥一行**

```bash
ssh-keygen -lf /root/.ssh/id_sealos-install.pub
cat /root/.ssh/id_sealos-install.pub
```

**新 Worker · 在云控制台按提示粘贴整行公钥**

```bash
read -r -p '原 Master 部署公钥 > ' DEPLOY_PUB
```

**新 Worker · 第一行和 Master 输出比对，第二行记作新机主机指纹**

```bash
printf '%s\n' "$DEPLOY_PUB" | ssh-keygen -lf -
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

确认第一行相同才继续。把 `MASTER` 改为实际源 IP。下面只追加正式部署公钥，保留原有授权。发现重复时先核实既有授权，不要再追加。

**新 Worker · 只授权首台 Master 的内网源地址**

```bash
MASTER=192.168.7.10
F=/root/.ssh/authorized_keys
test -s "$F" && test ! -L "$F" && test "$(stat -c %u "$F")" = 0 &&
  [[ $DEPLOY_PUB =~ ^ssh-ed25519\ [A-Za-z0-9+/]{68}\ sealos-default$ ]] &&
  ! grep -Fq "$(cut -d' ' -f2 <<< "$DEPLOY_PUB")" "$F" &&
  printf '\nfrom="%s",no-agent-forwarding,no-X11-forwarding %s\n' \
    "$MASTER" "$DEPLOY_PUB" >> "$F" &&
  echo '部署公钥已追加'
```

### C5　首次连接核实身份，然后预演

**Master · 提示时只在指纹与 C4 第二行一致后输入 yes**

```bash
ssh -i /root/.ssh/id_sealos-install -o IdentitiesOnly=yes \
  -o HostKeyAlgorithms=ssh-ed25519 -o StrictHostKeyChecking=ask \
  -o PasswordAuthentication=no root@"$WORKER" 'id -u; hostname -I'
```

**Master · 必须返回新机的 root 标识 0 和正确 IP，才执行预演**

```bash
python3 -I -B -u "$APP" add-worker --master-ip "$MASTER" \
  --ips "$WORKER" --plan && echo 'Worker 预演通过'
```

> **通过标准**　预演会暂存约 1.1 GiB 制品、核查机器身份和依赖，再清理暂存，不会加入节点。看到计划中的目标地址与“Worker 预演通过”才继续。Rocky 验签失败见 [故障排查](#p24)。

> **导航**　[下一步　正式加入并验收](#p16)

<a id="p16"></a>

## 16　C　保留集群加节点 · 加入 Worker，核对原集群 UID

在首台 Master 执行。已完成 C5 预演就只用下面第一条加入命令。使用预演时相同的地址，去掉 `--plan`。无需先在 Worker 上安装容器运行时。

从本版分包单机正式目录首次加一台 Worker，默认启用双机公网隔离、K9s 只读检查、跨节点 NFS 读写和报告。要求空闲的专用集群、无业务和存储、两台机器允许临时限制公网出站。已有业务或存储时，先评估影响，在普通加入命令后加 `--basic` 只做常规扩容。此模式不启用临时公网隔离、临时 NFS 或独立报告。已有稳定负载时不要直接照抄测试集群的命令。

### C6　正式加入

**Master · 单机首次增加一台 Worker，输入 C2 记录的 UID，只运行一次**

```bash
EXP=/opt/sealos-release/expand-$(date +%Y%m%d-%H%M%S)
read -r -p 'C2 确认要保留的 kube-system UID > ' KEEP &&
test -n "$KEEP" &&
python3 -I -B -u "$APP" add-worker --master-ip "$MASTER" \
  --ips "$WORKER" --expect-cluster-uid "$KEEP" \
  --isolate --test-nfs --run-dir "$EXP" </dev/null
```

`--master-ip` 固定为原首台 Master。`--ips` 填本次新增节点，单台也用复数。脚本会下发匹配系统的依赖、离线镜像，准备新节点，处理 kubelet 证书，再校验调度和网络。

**Master · 读取本次扩容结果，核对摘要和三份身份记录**

```bash
cat "$EXP/report.md"
(cd "$EXP" && sha256sum -c report.tar.gz.sha256 &&
  python3 -I -c '
import json, sys
files = ("before.json", "after.json", "final.json")
a, b, c = [json.load(open(f))["proof"] for f in files]
sys.exit(0 if len(a) == 10 and a == b == c else 1)
' &&
  echo '扩容前后 10 项身份一致')
cat "$EXP/nfs.json"
```

完整扩容验收应有 11 项 PASS。`continuity.jsonl` 是加入期间的 UID 采样，`before.json`、`after.json`、`final.json` 是 10 项身份记录。NFS 在临时共享上动态申请 32 MiB RWX 卷，Master 写随机标记，Worker 挂载读回，最后清理卷和测试服务。`egress.log` 应记录两台主机的出口检测和撤销。报告归档只用于核对，不含离线包和后续运维入口。

若节点已经 Ready 而验收失败，不要再次加入。先查 `report.md` 中第一个失败阶段和对应日志。若仅存储验收失败，核对上一次测试资源已收回，在[第 18 节](#p18)单独复验 NFS。

**已有多台节点**时，按 [第 17 节](#p17) 选择常规加入命令。需要临时隔离首个 Master 与本次新增节点并保存基础报告时，正式加入加 `--isolate --run-dir "$EXP"`，省略 `--test-nfs`。未指定的现有节点不在此次隔离范围内。

### C7　确认没有换集群

**Master · 检查 UID、节点数、角色和实际数据通路**

```bash
kubectl get ns kube-system -o jsonpath='{.metadata.uid}{"\n"}'
kubectl get nodes -o wide
kubectl get nodes -o name | wc -l
python3 -I -B -u "$APP" check --master-ip "$MASTER" \
  --worker-ip "$WORKER"
python3 -I -B -u "$APP" verify --master-ip "$MASTER" --smoke --k9s-ui
```

> **通过标准**　集群 UID 应和 C2 完全相同，节点数增加 1，旧 Master 仍为 Ready，新 IP 的 ROLE 为 worker、状态为 Ready。确认最后的多节点验收成功。`--smoke` 会创建并回收临时测试资源。

> **注意**　若只加入了一部分，或留下 `add.pending.json`，不要直接重跑 add-worker。先核对实际成员，按 [扩容恢复](#p25) 处理。若已成功，本节到此结束。

### 备选　只有新机初始私钥时

若还没做 C4、C5，可按 [初始授权](#p09)、[B3](#p10) 为实际新节点准备 `BOOT` 和 `FP`。保持 C1 设置的 WORKER 和 APP，不要照搬 B4 中另一台机器的地址。下条会直接执行加入，不能和 C6 连跑。

**⚠ 执行前核对 · Master · 仅选此方式时运行，单台新机，不能加 --plan**

```bash
python3 -I -B -u "$APP" add-worker --master-ip "$MASTER" \
  --ips "$WORKER" --bootstrap-key "$BOOT" --host-fingerprint "$FP"
```

核验后会记录主机信任并追加正式公钥。后续即使失败，已写入的授权可能保留。成功后做 C7，单独验证正式 SSH 登录，再按 [B9](#p13) 只收回自己新增的临时授权。

> **导航**　[继续扩容多台或增加 Master](#p17)　·　[验收与交付](#p18)

<a id="p17"></a>

## 17　C　保留集群加节点 · 多台 Worker 和增加 Master

需要更多计算资源就加入 Worker。需要增加控制面冗余才考虑加 Master。下列是独立示例，选择符合目标角色的一组，换成尚未入群的地址。

### 同时增加两台 Worker

先按 [C1 和 C2](#p14) 在原 Master 恢复 APP、MASTER 并记录集群 UID。对每台空机分别完成 C3 至 C5 的 SSH 身份核对。使用已建立信任的两台新机器，不传初始密钥。

**Master · 先核对清单和待加入机器**

```bash
python3 -I -B -u "$APP" add-worker --master-ip "$MASTER" \
  --ips 192.168.7.31 192.168.7.32 --plan
```

**⚠ 执行前核对 · Master · 两台全部通过且地址核对无误后执行**

```bash
python3 -I -B -u "$APP" add-worker --master-ip "$MASTER" \
  --ips 192.168.7.31 192.168.7.32
```

`--ips` 后用空格分隔 IPv4，每个地址只出现一次。不要把现有 Master、已加入的 Worker、逗号或 CIDR 写进去。批量场景必须预先配好所有目标的 SSH 信任。

### 从一个控制面扩到三个

先评估控制面变更窗口，备份 etcd 和集群资料并验证恢复方案，确认当前健康和 Master 之间的 2379、2380 等端口。下面两台示例控制面用 Ubuntu 22.04，先做与 C4、C5 相同的 SSH 准备。

**Master · 先预演增加两台控制面**

```bash
python3 -I -B -u "$APP" add-master --master-ip "$MASTER" \
  --ips 192.168.7.11 192.168.7.12 --plan
```

**⚠ 执行前核对 · Master · 核实预演、备份和变更许可后才执行**

```bash
python3 -I -B -u "$APP" add-master --master-ip "$MASTER" \
  --ips 192.168.7.11 192.168.7.12
```

**Master · 核对控制面角色、etcd 及节点就绪**

```bash
kubectl get nodes -o wide
kubectl -n kube-system get pods -l component=etcd -o wide
python3 -I -B -u "$APP" verify --master-ip "$MASTER" --smoke
```

> **注意**　多控制面要另行验证 API 入口、镜像仓库和故障切换。扩容后不能套用单 Master 的 reset/reinstall 或专用双节点的 roundtrip。项目没有 remove-master 子命令。

> **导航**　[检查交付组件](#p18)　·　[扩容中断](#p25)

<a id="p18"></a>

## 18　按需操作 · 验收插件，打开 K9s 和检查 NFS

单机和集群都能用这一节。重新登录时先按 [C1](#p14) 选原来使用的 APP，指定 MASTER。日常验收不必重装，也不需要为了检查再跑一次 fresh。

### 看现状

**Master · 核对现有节点、系统 Pod、Helm 和实时指标**

```bash
export KUBECONFIG=/etc/kubernetes/admin.conf
python3 -I -B -u "$APP" verify --master-ip "$MASTER"
kubectl get nodes -o wide
kubectl get pods -A
helm list -A
kubectl top nodes
```

| 检查对象 | 使用第 4 节默认分包的预期结果 |
| --- | --- |
| 控制面和节点 | Kubernetes v1.33.6。verify 查 API、etcd、Ready、kubelet 服务端证书和系统组件，节点数应与实际相符。 |
| Helm v3.21.0 | 四个 Release 为 deployed。Cilium 1.19.4 处理 Pod 网络，ingress-nginx Chart 4.15.1 处理入站流量。 |
| 指标和存储 | metrics-server Chart 3.13.1 提供资源指标。csi-driver-nfs Chart 4.13.6 提供驱动。常驻 NFS Server 和默认存储类见 [单机存储](#local-nfs)。 |
| K9s v0.60.0 | 首台 Master 上的终端管理程序，路径 /usr/local/bin/k9s。无需在 Worker 上找同名 Pod。 |

### 在终端打开 K9s

**Master · 只读打开，检查节点和 Pod 后退出**

```bash
k9s version --short
k9s --kubeconfig /etc/kubernetes/admin.conf --readonly -c nodes
```

输入 `:pods` 回车查看 Pod，`:nodes` 返回节点，`:q` 退出。`--readonly` 限制界面操作，不能代替账号授权。不要把管理员配置分发给普通用户。

### 验证真实网络和存储通路

**Master · 可选，创建临时资源后回收**

```bash
python3 -I -B -u "$APP" verify --master-ip "$MASTER" --smoke --k9s-ui
```

**已有一台 Master 和一台 Worker，只复查分包自带的 NFS 测试**

仅在两端就绪、无业务与存储的专用双机集群操作。`APP` 必须指向本版正式安装保留的 `sealos-kit/k8s.py`，同目录 `tools/` 内需有经过校验的 NFS 工具。指定现有 Worker 的私网地址。复验会短暂限制双机公网出站，使用临时回环 NFSv4.1 和 SSH 隧道。请保留管理连接，等任务自动回收资源。

```bash
NFS_RUN=/opt/sealos-release/nfs-$(date +%Y%m%d-%H%M%S)
python3 -I -B -u "$APP" verify --master-ip "$MASTER" \
  --test-nfs --worker-ip "$WORKER" --run-dir "$NFS_RUN" </dev/null &&
  (cd "$NFS_RUN" && sha256sum -c report.tar.gz.sha256 &&
   cat report.md nfs.json)
```

报告应有 5 项 PASS。脚本创建 32 MiB RWX 卷，Master 写入随机值后卸载，Worker 在同一卷上读回。两个 Pod 应分别在指定主机上以 `Succeeded` 和退出码 0 结束，`kubectl get pods` 显示 `Completed`。核对 `nfs.log` 中两条 SHA256 相同、`nfs.json` 中 `resources_reclaimed` 为 true。第一次挂载写入可能需要等待约 90 秒。复验失败先查日志和残留资源，不要再执行 `add-worker` 或清理集群。

**⚠ 执行前核对 · Master · 仅在已具备专用可写 NFSv4.1 测试共享时运行**

```bash
python3 -I -B -u "$APP" verify --master-ip "$MASTER" \
  --nfs-server 192.168.7.30 --nfs-share /dedicated-test
```

> **提示**　换成自己的服务器和专用导出目录，允许各节点挂载、匿名非 root 写入与回收。验证 32 MiB RWX 卷，Master 写标记，Worker 重挂读回。单机在 Master 重挂。必须确认测试 PV 已回收。不要填生产共享。

> **导航**　[双机交接](#p13)　·　[补装 K9s 与运维命令](#p31)

<a id="p19"></a>

## 19　按需操作 · 让脚本联网取包，再离线首装

这是路线 B 的备料替代步骤。只要 Master 或 Worker 有一台能联网，就可以先准备第 4 节的脚本。两台都不通公网时用 [本地下载方案](#p04)。

### 1　只上传入口和对应校验文件

从 [分包下载表](#p04) 只取 `k8s.py` 和 `k8s.py.sha256`，放进电脑上的 `~/sealos-media`。在 Master 按 S2 新建 `/opt/offline`。只传这两个文件。

**操作电脑 · 也可用批准的离线介质传给 Master**

```bash
cd "$HOME/sealos-media" &&
  scp -i "$HOME/.ssh/cloud.pem" -o IdentitiesOnly=yes \
    k8s.py k8s.py.sha256 root@192.168.7.10:/opt/offline/
```

**Master · 核对本版入口摘要，并确认有新版子命令**

```bash
cd /opt/offline &&
sha256sum -c k8s.py.sha256 &&
python3 -I -B k8s.py setup-nfs --help
```

### 2　准备 SSH，联网预检

按 B1 至 B4 准备初始密钥、指纹和变量。用下面一段替代 B5。Master 先探测发布 API，探测失败自动尝试 Worker。只有 Worker 能联网时，可在 `--jobs 8` 前加 `--source-on-worker`。

**Master · 联网下载发生在正式隔离前**

```bash
PRE=/opt/sealos-release/pre-$(date +%Y%m%d-%H%M%S)
echo "$PRE"
python3 -I -B -u "$ENTRY" fresh --check-only \
  --master-ip "$MASTER" --worker-ip "$WORKER" \
  --bootstrap-key "$BOOT" --host-fingerprint "$FP" \
  --split-release v1.11.0 --jobs 8 --run-dir "$PRE" &&
  D="$PRE/media" &&
  sed -n '3p' "$PRE/report.md" &&
  grep -c '| PASS | 0 |' "$PRE/report.md"
```

> **通过标准**　总结果 PASS 且 6 项通过，保留 PRE 和新 D，直接执行 [B6 正式安装](#p11)，不要再运行 B4 覆盖 D。这样分包只下载一次，正式安装直接使用已校验的本地文件。

### 只想下载单个附件

**已联网的 Linux · 在新的专用目录，用已校验的入口下载组件包**

```bash
SHA=52930e620e6f2e4ef3abc23b790798a9e79b696fe67e6f190797cdf2ed0306eb
python3 -I -B -u /opt/offline/k8s.py download --version v1.11.0 \
  --asset k8s-addons-amd64.tar.gz --sha256 "$SHA" --jobs 8
```

> **导航**　下载不安装。需要其他附件就同时换文件名和摘要。网络失败可在原目录重试。[下载选项和旧包参数](#p28)

<a id="p20"></a>

## 20　按需操作 · 使用自己下载的 Sealos 和 K8s

单机和双机都可替换官方归档和可信摘要，保留项目配套的组件包与依赖包。首装前先核对兼容范围。这里不做原地升级。

### 哪些包可以换

| 文件 | 下载来源与要求 |
| --- | --- |
| Sealos 二进制 | 从 [Sealos 官方 Releases](https://github.com/labring/sealos/releases) 取 Linux amd64 包。保留 sealos_X.Y.Z_linux_amd64.tar.gz 原名。当前入口接受 5.1.0 起的 5.x 稳定版，核对包内 CLI 实际版本。 |
| Kubernetes 镜像 | 从官方来源取得有版本标签的 labring/kubernetes:vX.Y.Z 单镜像 OCI tar。脚本筛选 1.32 至 1.35 的稳定版、linux/amd64、containerd、v1beta1 和 sealos.hub:5000。1.35 要求所有目标节点启用 cgroup v2。 |
| 配套组件与依赖 | 仍使用 `k8s-addons-amd64.tar.gz` 和 `linux-packages-amd64.tar.gz`，保留两个同名校验文件。内层文件会逐项核对。不能混入另一版本的同类包。 |

在可信的联网 Linux 备料机上，如果只有镜像引用，已安装且核实 Sealos 后，可依照项目的 [官方包说明](https://github.com/chenzhibin-246/sealos-k8s-addon/blob/v1.11.0/README.md#使用官方包自选版本) 导出。先核实来源，再记录自己导出文件的摘要。

**联网备料机 · 把变量换成已核实的镜像引用，只在新目录导出**

```bash
IMAGE=labring/kubernetes:v1.33.6
sealos pull "$IMAGE" &&
  sealos save -o kubernetes.tar "$IMAGE" &&
  sha256sum kubernetes.tar > kubernetes.tar.sha256
```

### 把四个包传给安装命令

将四个归档和同名校验文件放入空目录。单机依次做 A1 至 A5，A1 和 A3 的 D 都指向新目录。双机按 B1 至 B4 授权，改 D 后执行 B5、B6。逐文件参数仅供双机 fresh，示例如下。

**Master · 手动指定路径的预检示例，不再同时传 --offline-dir**

```bash
PRE=/opt/sealos-release/pre-$(date +%Y%m%d-%H%M%S)
python3 -I -B -u "$ENTRY" fresh --check-only \
  --master-ip "$MASTER" --worker-ip "$WORKER" \
  --bootstrap-key "$BOOT" --host-fingerprint "$FP" \
  --sealos-tar /opt/cli/sealos_5.1.1_linux_amd64.tar.gz \
  --k8s-tar /opt/images/kubernetes.tar \
  --addons-tar /opt/parts/k8s-addons-amd64.tar.gz \
  --packages-tar /opt/parts/linux-packages-amd64.tar.gz \
  --run-dir "$PRE"
```

> **注意**　预检总状态 PASS 且 6 项通过后，将 B6 的 `--offline-dir "$D"` 替换成相同四个路径参数并用新 RUN。预检范围不保证所有组合实测通过。更换原始集群镜像后，现有固定清理工具可能拒绝移除、重置和重装。

> **导航**　[查看文件选择和摘要参数](#p28)　·　[正式运行后验收](#p12)

<a id="p21"></a>

## 21　维护与恢复 · 只移除一台空闲 Worker

先按 C1 选择原安装工具目录并设置 MASTER。要把单机扩成集群请回 [路线 C](#p14)。这里会缩减集群，适用于本项目管理且清理工具支持的专用空闲节点。

> **注意**　迁出业务并确认备份可恢复。核实没有业务 Pod、本地 PV、挂载或其他运行时。普通移除会删除目标节点的 Kubernetes、容器运行时数据和集群网络。不会删除云主机，通常保留系统依赖和部署 SSH 授权。

### 1　查看实际目标，只做预演

**Master · 修改 WORKER，只指定这次要移除的一个 IP**

```bash
WORKER=192.168.7.20
kubectl get nodes -o wide
kubectl get pods -A -o wide
kubectl get pv,pvc,sc -A
python3 -I -B -u "$APP" remove-worker --master-ip "$MASTER" \
  --ip "$WORKER" --plan
```

输出应包含集群 UID、目标 Worker 的 IP、名称和 Node UID。对照现有节点确认唯一目标。预演会暂存核验工具，不会封锁或删除节点。任何检查失败均先停下。

### 2　手动输入确认值，再单独执行移除

**Master · 只输入预演中的 Node UID**

```bash
read -r -p '已核对的目标 Worker UID > ' WUID
```

**⚠ 删除数据 · Master · 会删除这台 Worker 的集群环境**

```bash
test -n "$WUID" && python3 -I -B -u "$APP" remove-worker \
  --master-ip "$MASTER" --ip "$WORKER" --expect-node-uid "$WUID"
```

**Master · 确认目标已消失，剩余节点仍可用**

```bash
kubectl get nodes -o wide
python3 -I -B -u "$APP" verify --master-ip "$MASTER"
```

> **通过标准**　看到“Worker 已移除，剩余节点验收通过”，列表无目标、剩余节点 Ready、验收通过。只移除到此结束。若继续卸载整个集群，必须确认只剩一个 Master 才进入下一节。

### 两个容易混淆的选项

- `--ip` 只移除一个目标，加入节点用 `--ips`。移除后若希望重新加入原集群，确认原 SSH 信任仍有效，再走 C5 至 C7。新 Node UID 会变化。
- `--prepare-rejoin` 用于后续重建引发的部署密钥轮换。它准备两小时限时凭据，普通下线不加。若已经准备了重加凭据，不要再为该目标执行 add-worker --plan。双机重建优先用专用流程自动衔接。
- 预演会列出原 Master 来源、固定授权选项、Ed25519 格式及 `sealos-default` 标记全部匹配的部署指纹。核对后再继续。新密钥通过独立 SSH 登录验证后，脚本只回收本次清单内的旧部署授权和临时授权，再复核其余条目未变。发现重复、异常或记录变动时会停止。云登录密钥和主机 SSH 身份不用更换。

> **导航**　[只剩一台 Master 时重置](#p22)　·　[移除中断](#p25)　·　[删除参数说明](#p30)

<a id="p22"></a>

## 22　维护与恢复 · 仅剩一台 Master 时卸载或重装

适用于本项目部署的受支持原始 Kubernetes 镜像和 Ubuntu 22.04 专用 Master。若仍有 Worker，先评估 [逐台移除](#p21)。要保持现有集群并新增节点，请离开本节，直接到 [路线 C](#p14)。

> **注意**　本节两项操作都会删除旧集群、工作负载、证书和 etcd 数据。先停写，备份应用配置、etcd 和卷数据到集群外并验证恢复。不要在线上集群试命令。旧 kubeconfig 在重装后失效。

### 1　确认范围并预演

先按 C1 确认 MASTER。核实只有一个 Ready 的控制面、无其他业务和存储。操作期间不要并发变更。旧版完整包用原入口，分包可用原任务的 APP。若只有本版单文件和四分包，按下方“从四分包卸载”操作，仍须有可信的本机部署记录。

**Master · 业务和存储不清楚时不能继续**

```bash
kubectl get nodes -o wide
kubectl get ns
kubectl get deploy,ds,sts,job,cronjob,ingress,pod -A
kubectl get pv,pvc,sc -A
```

### 从四分包卸载，独立执行到空机为止

**Master · 仅预演**。`D` 填已按第 5 节校验的目录。按实际地址修改 MASTER。任务目录在介质目录外，至少预留 5 GiB 空间。

```bash
MASTER=192.168.7.10
D=/opt/offline
ENTRY="$D/k8s.py"
PRE=/opt/sealos-release/reset-plan-$(date +%Y%m%d-%H%M%S)
python3 -I -B -u "$ENTRY" reset --master-ip "$MASTER" \
  --offline-dir "$D" --plan --run-dir "$PRE" &&
  cat "$PRE/report.md" && tail -n 25 "$PRE/reset-plan.log"
```

**⚠ 删除数据 · Master · 仅限上一步预演通过且自己核实过的旧集群**。确认目标 IP、清理范围、无 PV/PVC 和报告中的“清理前 UID”。输入这个 UID 后会真正删除。

```bash
RESET=/opt/sealos-release/reset-$(date +%Y%m%d-%H%M%S)
read -r -p '确认删除的 kube-system UID > ' CUID &&
test -n "$CUID" && python3 -I -B -u "$ENTRY" reset \
  --master-ip "$MASTER" --offline-dir "$D" --expect-cluster-uid "$CUID" \
  --run-dir "$RESET" </dev/null &&
  cat "$RESET/report.md" &&
  (cd "$RESET" && sha256sum -c report.tar.gz.sha256)
```

预演 5 项，正式清理 6 项。成功后保留四分包和报告，脚本回收临时组装目录。此路线到此结束。要重新首装可按 [A1](#p06) 开始，不能再执行下方删除命令。

### 从原维护目录卸载或重装，和上面的分包方式二选一

**Master · 只卸载时，预演 reset**

```bash
python3 -I -B -u "$APP" reset --master-ip "$MASTER" --plan
```

**Master · 只重装时，预演 reinstall**

```bash
python3 -I -B -u "$APP" reinstall --master-ip "$MASTER" --plan
```

确认所选操作预演中的目标 IP、拟清理内容、`PV/PVC 总计 0` 和“仅预演”。出现任何异常先停下。下面只填当前确认的 kube-system UID，不能用 Master 或 Worker 的 Node UID。

**Master · 手填所选预演输出的集群 UID**

```bash
read -r -p '确认要删除的原集群 UID > ' CUID
```

### 2　只执行与预演对应的正式操作

**⚠ 删除数据 · Master · 选择一，卸载后停在空机**

```bash
test -n "$CUID" && python3 -I -B -u "$APP" reset \
  --master-ip "$MASTER" --expect-cluster-uid "$CUID"
```

看到“reset 完成，主机已通过空环境检查”及原 UID。复查 `systemctl is-active kubelet containerd` 和 `ss -lnt`，确认服务不再运行，6443 等集群端口已释放。原云登录、保留的离线包和外部存储仍需单独管理。

**⚠ 删除数据 · Master · 选择二，从运行中的单 Master 直接重装**

```bash
test -n "$CUID" && python3 -I -B -u "$APP" reinstall \
  --master-ip "$MASTER" --expect-cluster-uid "$CUID"
```

重装成功会打印新旧 UID。确认 UID 变化并按 [组件验收](#p18) 复核。不要先跑 reset 再跑 reinstall。两者都不提供自动回滚，也不会替你恢复业务。

> **导航**　[危险参数](#p30)　·　[有未完成的 reset 记录](#p25)

<a id="p23"></a>

## 23　维护与恢复 · 仅在专用测试集群重建双节点

本节针对使用 v1.11.0 四个原始分包的专用双节点集群。只用于已确认可销毁的测试环境。已有一个 Master 想增加 Worker 请走 C。重建会丢失旧集群、etcd 和旧部署密钥，无法靠脚本自动回滚。

### 1　核对当前状态和两个 UID

先按 C1 恢复 APP 和 MASTER。将 WORKER 重新指定为现有 Worker。确认恰好两台 Ready、无业务和额外命名空间、PV、PVC、StorageClass 或未完成任务。备份并验证可恢复。核实 Master 任务盘至少空余 10 GiB，Worker /var/tmp 至少 5 GiB。

**Master · 检查已入群的原 Worker，当前步骤不删除**

```bash
WORKER=192.168.7.20
D=/opt/offline
kubectl get nodes -o wide
kubectl get ns
kubectl get pods,deploy,ds,sts,ingress,job,cronjob -A
kubectl get pv,pvc,sc -A
python3 -I -B -u "$APP" check --master-ip "$MASTER" \
  --worker-ip "$WORKER" --before-reset
```

交叉核对原报告与本次输出。检查中显示的“当前 kube-system UID”对应 CUID，“当前 Worker UID”对应 WUID。按 B3 从可信控制台重新核实并设置 FP。D 要指向已核验的四包目录，联网预检可能用的是另一个 PRE/media。

**Master · 按提示分别输入两行值，不能动态获取后直接删除**

```bash
read -r -p '旧 kube-system UID > ' CUID &&
  read -r -p '旧 Worker UID > ' WUID &&
  printf '%s\n' "$MASTER" "$WORKER" "$CUID" "$WUID" "$FP" "$D"
```

### 2　选择一种重建方式，不能连续执行两种

**方式一　清理后先单机首装，再原地扩容 Worker**。适合验证新集群扩容时保留 UID。需要本版入口、本地四分包和至少 12 GiB 可用工作空间。使用第 1 步的两个旧 UID 和可信 Worker 主机指纹，不需要初始私钥。下列预演只暂存和核对，不增删集群成员。

```bash
ENTRY="$D/k8s.py"
PRE=/opt/sealos-release/expand-plan-$(date +%Y%m%d-%H%M%S)
python3 -I -B -u "$ENTRY" roundtrip --single-then-expand \
  --master-ip "$MASTER" --worker-ip "$WORKER" --offline-dir "$D" \
  --expect-cluster-uid "$CUID" --expect-node-uid "$WUID" \
  --host-fingerprint "$FP" --plan --run-dir "$PRE" </dev/null &&
  cat "$PRE/report.md" && grep '待轮换' "$PRE/remove-plan.log"
```

**⚠ 删除数据 · Master · 确认双机、介质、授权清单和清理范围正确后执行一次**。正式命令会重做预检。即使省略单独预演，也必须先核对两个旧 UID、指纹和备份。开始后不再要求键盘确认。

```bash
ENTRY="$D/k8s.py"
RUN=/opt/sealos-release/single-expand-$(date +%Y%m%d-%H%M%S)
python3 -I -B -u "$ENTRY" roundtrip --single-then-expand \
  --master-ip "$MASTER" --worker-ip "$WORKER" --offline-dir "$D" \
  --expect-cluster-uid "$CUID" --expect-node-uid "$WUID" \
  --host-fingerprint "$FP" --run-dir "$RUN" </dev/null
```

脚本核对双机、四包和原集群，启用两机公网隔离，移除 Worker，按分包重置，做空机预检，再用 `install --offline-dir` 创建单机集群。随后按新 UID 执行 `add-worker`，验证 K9s、跨节点读写及控制面连续性，最后撤销临时网络规则。只读预检和备料不访问在线软件源。临时规则覆盖移除到终检期间的公网出站，保留内网和管理连接的回包。

**Master · 核实总报告和分项报告**

```bash
cat "$RUN/report.md"
for part in reset precheck single expansion; do
  grep -E 'PASS|FAIL|UID' "$RUN/$part/report.md"
done
(cd "$RUN" && sha256sum -c report.tar.gz.sha256)
kubectl get nodes -o wide
kubectl get ns kube-system -o jsonpath='{.metadata.uid}{"\n"}'
```

总报告 10 个阶段，包含 6 项清理、6 项空机预检、8 项单机首装和 11 项扩容验收四份子报告。旧集群删除后新 UID 必须变化。`single/report.md` 的新 UID、`expansion/report.md` 的扩容前后与终检 UID、上面的实时 UID 应相同。`report.tar.gz` 可供审计。另行保留整个 `$RUN/single` 目录供以后维护，入口是 `$RUN/single/sealos-kit/k8s.py`。若中断，按 [第 25 节](#p25) 查状态，禁止原样重放删除命令。

**方式二　按原双机 15 阶段重建**。不带 `--single-then-expand` 时，`roundtrip` 不接受 `--plan`。内部预演通过后会继续删除。若已做方式一，跳过下方操作。

**⚠ 删除数据 · Master · 删除旧集群，重建并重新加入 Worker**

```bash
RUN=/opt/sealos-release/rebuild-$(date +%Y%m%d-%H%M%S)
echo "$RUN"
test -n "$CUID" && test -n "$WUID" && test -n "$FP" && test -d "$D" &&
python3 -I -B -u "$APP" roundtrip \
  --master-ip "$MASTER" --worker-ip "$WORKER" \
  --expect-cluster-uid "$CUID" --expect-node-uid "$WUID" \
  --host-fingerprint "$FP" --offline-dir "$D" --isolate --run-dir "$RUN"
```

先核验分包、主机和依赖，移除 Worker、重置 Master，再进入 15 阶段首装。脚本负责凭据衔接。联网备料时用 `--split-release v1.11.0` 替换 `--offline-dir "$D"` 并去掉本地目录的 test 条件。不要先手动移除。

> **通过标准**　按 B7 查本次新报告。应有 15 项 PASS，两机均 Ready，“重建复核”显示集群 UID、节点 UID 和 CA 已更新。换用本次 RUN 的维护入口。不要重放旧删除命令。

> **导航**　[验收标准](#p12)　·　[重建中断](#p25)

<a id="p24"></a>

## 24　维护与恢复 · 预检失败，先看第一条错误

先记录执行的命令、所在主机、时间、版本和第一条错误。不要粘贴私钥、口令或管理员 kubeconfig。单机和双机预检均用 PRE，正式安装用 RUN。

**Master · 用实际路径恢复 PRE。正式安装失败时将 PRE 换成 RUN**

```bash
grep -nE 'FAIL|错误|任务失败|处理建议' "$PRE/report.md"
ls -lt "$PRE"/*.log
tail -n 25 "$PRE/hosts.log"
```

准备阶段失败可能还没有 hosts.log，先看终端和 report.md。如果连报告都没有，先看脚本路径、参数、父目录权限与执行锁。

### 先按错误定位

| 现象或关键词 | 检查和处理方法 |
| --- | --- |
| unrecognized arguments | 若 install 不认 --offline-dir，请换 [第 4 节新脚本](#p04) 和匹配的校验文件，重新校验。 |
| 找不到文件、变量为空 | `printf '%s\n' "$APP" "$ENTRY" "$D" "$PRE" "$RUN"`。换窗口后变量会丢失。A 回 A1，B 回 B4，已有集群按 C1 恢复。不要自动选最新目录。 |
| Permission denied 或指纹不符 | 先辨认是电脑登录、Master 自连还是访问新 Worker。查 TCP 22、root 公钥策略、私钥权限及授权时限。通过控制台核对主机密钥，不要跳过校验或盲删 known_hosts。 |
| 没有 authorized_keys 或未追加 | 在新机确认原 root 登录方式。若文件不存在，请管理员先配置批准的登录公钥，目录权限 700、文件 600、root 持有。已有同名备注先核对对应公钥，不要覆盖文件。 |
| 校验失败、多个候选 | 确认下载的是发布附件，文件名无 .txt、(1) 或解压目录。取回同版 .sha256，保持每类一个包。混放时整理至新目录或手工指定四个归档。 |
| 磁盘、Swap、内核或端口 | 按第 3 节核对。用 `ss -lntup` 定位占用，由服务负责人处理。先扩容磁盘，再根据系统策略关闭 Swap、补工具和内核模块。空机仅 IPv4 转发为 WARN 时脚本可在安装时启用。 |
| 已有集群、容器或 .sealos | 查原机器用途，已有 Master 应走 C。身份不清先停下，不能删除真实集群目录。 |

### NFS 主服务已启动，辅助服务失败或跟踪管道缺失

从[本机 NFS 修复步骤](#nfs-recovery)开始。先核对挂载点、服务状态和客户端，再决定是否申请维护窗口。不要重新初始化数据盘。

### Rocky 提示 NOKEY 350d275d

**Rocky 新节点 · 核对发行版提供的文件和完整指纹**

```bash
rpm -V rocky-gpg-keys
gpg --show-keys --with-fingerprint /etc/pki/rpm-gpg/RPM-GPG-KEY-Rocky-9
```

第一条无差异且成功，第二条与 [Rocky 官方发布公钥](https://rockylinux.org/resources/gpg-key-info) 一致才可继续。完整指纹为 `21CB 256A E16F C54C 6E65 2949 702D 426D 350D 275D`。预检和扩容预演不会导入。正式 fresh 支持受限修复，本手册要求先解决预检失败。

**⚠ 执行前核对 · Rocky 新节点 · 仅在文件完整、指纹相同且获准修改系统信任时执行**

```bash
rpmkeys --import /etc/pki/rpm-gpg/RPM-GPG-KEY-Rocky-9
```

> **导航**　重新做 [B5 带包预检](#p10) 或 [C5 扩容预演](#p15)。若签名、包头或来源异常就停止，不要跳过验签。

<a id="p25"></a>

## 25　维护与恢复 · 安装中断后怎么安全恢复

先查当前进程，再查真实成员、状态文件和第一条失败记录。若原任务仍在运行，继续观察。不要并发安装、删除 pending 文件或重复执行销毁命令。

**Master · 先检查任务和集群状态**

```bash
pgrep -af '[k]8s.py'
ls -l /var/lib/sealos-k8s-setup/*.pending.json \
  /var/lib/sealos-k8s-reset/pending.json
if test -s /etc/kubernetes/admin.conf && command -v kubectl; then
  export KUBECONFIG=/etc/kubernetes/admin.conf
  kubectl get nodes -o wide
  kubectl get csr
  kubectl get pods -A
fi
```

没有匹配的进程或文件时可能返回非零。不要据此认定卸载完成。A、B 或分包重建用当次任务的 `report.md`、`state.json` 和日志。`RUNNING` 但进程已退出时先查明断电、SSH 中断或被终止的原因。

| 当前状态 | 下一步 |
| --- | --- |
| 尚未开始安装 | 下载失败看 download.log，主机检查失败看 hosts.log，依赖看 master-check.log 与 worker-dependencies.log。修复后确认仍是空机，用新的 PRE 重做预检。 |
| 首台安装失败 | 检查 install.log。存在 bootstrap.pending.json 且机器和身份吻合，使用下方 resume。它可能再次部署 Helm 插件。 |
| 加入新节点失败 | 检查 add-worker.log、Clusterfile、当前节点、CSR 和 etcd。只有目标均已正确加入且保留暂存目录，才可用 finish-add 继续导入镜像、证书和验收。部分加入就停止。 |
| 移除或重置未收尾 | remove.pending.json 出现时，确认两侧都已移除，使用原命令与原 Node UID 收尾。reset 的 pending.json 只在核实已卸载后，以原 IP、原集群 UID 执行原 reset 操作收尾。 |
| 节点未就绪或 NFS 失败 | 用 `kubectl get events -A --sort-by=.metadata.creationTimestamp` 查看近期事件。查 nfs.log、两端 2049、`findmnt -t nfs,nfs4`、nfsd 和回环反向转发。核对遗留测试卷，不要强拆业务挂载。 |

### 只选择与当前状态相符的恢复命令

**⚠ 执行前核对 · Master · 只续当前首节点安装，确认原 APP、MASTER 和记录匹配**

```bash
python3 -I -B -u "$APP" resume --master-ip "$MASTER"
```

**⚠ 执行前核对 · Master · 只收尾已加入的节点，不重复执行 add**

```bash
python3 -I -B -u "$APP" finish-add --master-ip "$MASTER"
```

> **注意**　A 或 B 若在初装中断，APP 取故障任务的 `$RUN/sealos-kit/k8s.py`，先核对文件确实存在。收尾后重新 verify。局部恢复不能代替原流程的完整验收。分包重建失败没有自动回滚。

### 清理后单机首装再扩容的中断处理

先看 `$RUN/report.md` 第一处 FAIL，再查对应子目录的 `report.md`、`state.json` 和阶段日志。只读复查 API 时显式设置 `export KUBECONFIG=/etc/kubernetes/admin.conf`。控制面尚未建立时，先看 `single/install.log`。

| 失败阶段 | 先查什么 | 恢复边界 |
| --- | --- | --- |
| remove-worker | `remove-worker.log`、节点、Clusterfile 与原任务 UID | Rocky 的 KUBE 集合若暂时被内核占用，会按 1、2、4 秒间隔复核重试。持续失败先确认 IPVS 与所属网络规则。不要清空所有防火墙规则。两侧都已移除且 pending 记录匹配时，才用原 `reset-kit/k8s.py remove-worker` 和原节点 UID 继续收尾。 |
| reset | `reset/reset.log`、原 UID、重置记录 | 只在已确认旧集群已卸载而收尾未完成时，使用相同原 UID 和分包另指定全新报告目录继续 reset。不要猜测 UID。 |
| install | `single/install.log`、bootstrap.pending.json | 此时 APP 是 `$RUN/single/sealos-kit/k8s.py`。按上文条件判断能否 resume。 |
| expand | `expansion/report.md`、add-worker.log、节点与卷 | 若已加入，按实际进度核对 add.pending.json。只在加入未收尾时考虑 finish-add。验收失败单独查 `nfs.log`、`health.json` 或 `verify.log`，不要重复添加。 |
| 报告归档或隔离恢复 | 总报告、`egress.log`、nft 表及定时器 | 核实服务状态，保留原始记录。只处理本次任务名对应的临时规则。归档失败时直接从任务目录取报告，不重新部署。 |

> **导航**　[重新验收](#p18)　·　[查看可用命令](#p31)

<a id="p26"></a>

## 26　参数手册 · 怎样读一条 k8s.py 命令

先选子命令，再按场景传参数。参数名以两个半角短横线开头。以下是写法示意，不能把尖括号内的说明原样粘贴到终端。

```text
python3 -I -B -u <入口路径> <子命令> --参数名 <值> [可选开关]
```

- `-I` 隔离 Python 运行环境，`-B` 不写字节码文件，`-u` 及时输出日志。它们在脚本路径前面。`--isolate` 属于部署脚本，控制的是网络。参见 [Python 参数说明](https://docs.python.org/3/using/cmdline.html)。
- `"$MASTER"` 表示取当前 Bash 窗口中名为 MASTER 的值。行尾的反斜线把多行接为一条命令，反斜线后不要加空格。`&&` 表示前一步成功后才继续。`[ ]` 表示说明中的可选项，实际命令不输入括号。
- `--check-only`、`--plan` 等是开关，直接写名称。关闭时去掉开关，不要追加 false。`--master-ip` 等必须跟值，中间至少一个空格。

### 15 个部署者命令

| 命令 | 选它的条件 | 从哪里开始 |
| --- | --- | --- |
| `check` | 查本机或现有集群。带 --offline-dir 时只预检空机和分包。 | [单机预检](#p06) |
| `install` | 配合 --offline-dir 用四包建立一台可扩容的 Master。 | [单机安装](#p07) |
| `setup-nfs` | 在原 Master 补齐常驻 NFS、接入外部共享或复验本机存储类。 | [NFS 服务与存储类](#local-nfs) |
| `fresh` | Master 和 Worker 都是空机。可先预检。 | [双机预检](#p10) |
| `download` | 只在联网机获取并校验一个附件。 | [联网备料](#p19) |
| `verify` | 检查已部署的集群，按需增加网络、K9s 和存储测试。 | [组件验收](#p18) |
| `install-k9s` | 在原首台 Master 上检查、补装或显式替换 K9s。 | [工具管理](#p31) |
| `add-worker` | 保留原集群，增加工作节点。 | [扩容准备](#p14) |
| `add-master` | 向原集群增加控制面节点。 | [控制面扩容](#p17) |
| `remove-worker` | 只移除已迁空的一台 Worker。 | [移除节点](#p21) |
| `reset` | 清理只剩一个 Ubuntu Master 的集群。可用 --offline-dir 自动组装清理工具。 | [卸载](#p22) |
| `reinstall` | 仅剩一个 Ubuntu Master 时清理并原机重装。 | [单机重装](#p22) |
| `roundtrip` | 允许销毁的受支持双节点测试集群，清理后重新建群。 | [双机重建](#p23) |
| `resume` | 核实原记录后继续未完成的首节点安装。 | [中断恢复](#p25) |
| `finish-add` | 确认目标已加入，只完成未结束的扩容工作。 | [扩容收尾](#p25) |

> **导航**　[主机与预检](#p27)　·　[归档与摘要](#p28)　·　[下载和旧包](#p29)　·　[扩容与删除](#p30)　·　[验收与帮助](#p31)

<a id="p27"></a>

## 27　参数手册 · 主机、SSH、预检和任务目录

以 B6 为例。必填条件跟着子命令变化。没有说明默认值的身份参数由部署者明确提供，不会从公网入口或机器名称推断。

| 选项 | 何时用 | 填什么、会做什么 |
| --- | --- | --- |
| `--master-ip` | 首台主机必填 | 如 `192.168.7.10`。install、check、fresh、verify、扩容、清理等均填首个 Master 的私网 IPv4，不填公网入口或新增节点。 |
| `--worker-ip` | 双节点必填 | fresh 填新 Worker，roundtrip 和 verify --test-nfs 填现有 Worker。普通 check 可查原 Worker，不能同时指定分包。单机不用，扩容用 --ips。 |
| `--bootstrap-key` | 新机必填 | 如 `/root/.ssh/sealos-first`。Master 上的初始私钥绝对路径，属主 root、权限 600 或 400，不是 .pub。fresh 仅在已有有效的重加凭据时可省。扩容时见下方说明。 |
| `--host-fingerprint` | 目标身份 | 填 Worker 控制台核实的 `SHA256:…` 完整值，冒号后 43 个字符。fresh 和分包 roundtrip 必填。add-worker 或 add-master 首次认证时与 --bootstrap-key 成对使用，限单台且不能同时预演。 |
| `--check-only` | 首装预检 | 单机 install --offline-dir 只预检 6 项。双机 fresh 不带包查 3 项，带包查 6 项。正式安装去掉此项。 |
| `--before-reset` | check 可选 | 配合 --worker-ip 检查现有双机、附加清理清单和依赖预演。不会删除集群。v1.7.0 不支持。 |
| `--isolate` | 网络开关 | 正式分包 install、fresh 和分包 roundtrip 默认隔离公网。旧完整包 roundtrip 要明确加此项。add-worker、add-master 加此项隔离原首台 Master 和新增节点并写报告。只预演时不启用。 |
| `--run-dir` | 可选 | 分包 install、check、reset 及 fresh、roundtrip、扩容和 verify --test-nfs 支持。须为新的绝对路径，禁用软链接。默认 `/opt/sealos-release/run-随机值`。在介质和维护目录之外创建。扩容指定此项会同时启用隔离。 |
| `--single-then-expand` | 专用双机测试 | 与 roundtrip 和本地 --offline-dir 同用，先重置旧集群，再建单机和扩容验收。必须提供原集群 UID、原 Worker UID 和主机指纹。预演加 --plan。 |

### 五个常用变量

| 变量 | 从哪里得到 | 填错时常见现象 |
| --- | --- | --- |
| `ENTRY` | 单机和双机共用的新版入口，如 `/opt/offline/k8s.py`。 | 把裸入口当运维目录用，会报缺少离线制品。 |
| `APP` | 原正式任务的 `$RUN/sealos-kit/k8s.py`。A、B 相同。 | 同一台机器有多次任务时，拿错版本或错误的锁文件。 |
| `D` | 四个原始分包和校验文件所在目录，如 `/opt/offline`。 | 填 .tar 的路径会报目录错误。 |
| `PRE` | 本次预检的全新目录，联网预检下载至其 media 子目录。 | 旧目录存在会被拒绝，指到其他任务会误读结果。 |
| `RUN` | 正式安装或重建的全新任务目录。跑完以后要保留。 | 新任务不能复用旧目录。不要放在 .ssh、K8s 数据和清理范围内。 |

> **提示**　单机的 install --offline-dir 加 `--check-only` 等价于 check --offline-dir。双机用 fresh --check-only。`--plan` 用于预演扩容和维护。

> **导航**　[回到双机首装](#p10)　·　[继续看介质参数](#p28)

<a id="p28"></a>

## 28　参数手册 · 本地目录、四个分包和摘要

单机 install 和 check 使用 --offline-dir，四个归档旁须有同名 .sha256。逐文件路径和摘要参数仅用于双机 fresh。

| 选项 | 何时用 | 填什么、会做什么 |
| --- | --- | --- |
| `--offline-dir` | 本地来源 | 填 Master 上的四包目录。新版 install、check、fresh、reset 和分包 roundtrip 支持。不能与 --split-release、--source-on-worker、--archive 或 --version 混用。 |
| `--sealos-tar` | 三项同填 | 指定 CLI 归档，如 `/opt/cli/sealos_5.1.1_linux_amd64.tar.gz`。仅 fresh 手动路径模式，与另两项一起给。 |
| `--k8s-tar` | 三项同填 | 指定集群 OCI 镜像归档，如 `/opt/images/kubernetes.tar`。不能传 CLI、组件包或一个镜像仓库地址。 |
| `--addons-tar` | 三项同填 | 指定 `k8s-addons-amd64.tar.gz`。三个参数各取一个不同文件，不能再传 --offline-dir。组件归档不含主机依赖。 |
| `--packages-tar` | 依赖可选 | Linux 依赖压缩包路径。例如 `/opt/parts/linux-packages-amd64.tar.gz`。可配合本地目录或三个归档，默认查找相邻依赖。 |
| `--packages-dir` | 二选一 | 解压后才用，例如 `/opt/parts/linux-packages`，其中有 deb/、rpm/ 和 SHA256SUMS。不能和 --packages-tar 或 --packages-sha256 同用。目录与包同时存在时明确选一个。 |
| `--sealos-sha256` | 摘要可选 | 填 Sealos 二进制安装归档的可信摘要，不是解压后可执行文件的摘要。 |
| `--k8s-sha256` | 摘要可选 | 填 Kubernetes 镜像 tar 文件的可信摘要，不用 OCI 内部镜像 digest。 |
| `--addons-sha256` | 摘要可选 | 填组件归档的摘要，不能填 Linux 依赖包摘要。组件内部还有固定清单。 |
| `--packages-sha256` | 摘要可选 | 仅用于 Linux 依赖压缩包。四个分包摘要均可用原名后追加 .sha256 的文件代替。联网分包不接收这些单包参数。 |

### 组合示例

```text
--offline-dir /opt/offline
```

一个可信目录中各放一套。自动扫描时只保留一个 CLI、一个 Kubernetes 镜像和一套配套组件。Linux 依赖使用约定的文件名或目录结构。

```text
--sealos-tar /opt/cli/sealos_5.1.1_linux_amd64.tar.gz
--k8s-tar /opt/images/kubernetes.tar
--addons-tar /opt/parts/k8s-addons-amd64.tar.gz
--packages-tar /opt/parts/linux-packages-amd64.tar.gz
```

逐文件写法适合不同目录。以上四行展示参数取值，完整可执行示例见 [自选版本](#p20)。已有解压依赖目录时，用 `--packages-dir /opt/parts/linux-packages` 替换最后一项。

> **注意**　摘要参数都填 64 位小写十六进制值。相邻校验文件通常为 `文件原名.sha256`，里面是单个摘要或摘要与文件名。若同时传值和校验文件，两者必须一致。不要把 SSH 的 SHA256: 指纹当成文件摘要。

> **导航**　[查看发布文件](#p04)　·　[联网备料与旧版完整包](#p29)

<a id="p29"></a>

## 29　参数手册 · 联网下载、旧完整包和 NFS 选项

单机分包走本地 --offline-dir。双机可以用 --split-release 先取包。旧版完整包和四个独立分包必须区分开。

| 选项 | 何时用 | 填什么、会做什么 |
| --- | --- | --- |
| `--split-release` | 分包来源 | 在 fresh 或 roundtrip 填 `v1.11.0`。自动获取四个归档及其校验文件。只使用当前已验证的入口，不替换脚本。 |
| `--source-on-worker` | 可选开关 | 和 --split-release 同用时指定 Worker 联网并回传，默认优先探测 Master。旧完整包 fresh 也可从 Worker 的绝对路径取包。目录模式不可用。 |
| `--release-checksums` | 按版本 | 仅 --split-release。入口已内置 v1.8.0、v1.8.1、v1.9.0、v1.10.0、v1.10.1 和 v1.11.0 的分包摘要，其他标签要传可信本地 SHA256SUMS 绝对路径。四个归档各一行，小写摘要、两个空格、原文件名。 |
| `--jobs` | 下载可选 | `--jobs 8` 表示下载并发数 8，默认 8，范围 1 至 64。用于 download 或需要下载的 fresh、roundtrip，不控制加入节点数。 |
| `--version` | 指定发布 | download 必填，如 `v1.11.0`。在 fresh、roundtrip 中只指有完整包的旧发布版，要和 --sha256 搭配，不是切换 K8s 版本。 |
| `--asset` | 单附件 | download 指定发布页上的原始文件名，如 `k8s-addons-amd64.tar.gz`。v1.11.0 分包要用该选项，同时提供目标摘要。 |
| `--overlay` | 旧增量包 | 仅 download。有旧版增量包的发布才用，与 --asset 互斥。两个都省略时尝试下载旧完整包。 |
| `--archive` | 旧完整包 | fresh 或 roundtrip 读本地 `sealos-kit-amd64.tar`，需同名 .sha256 和配套入口。不会自动联网。不接受组件包、增量包或单个集群镜像。 |
| `--sha256` | 可信摘要 | download 的目标附件及旧版完整包路线必填。值为 64 位小写十六进制字符串，不传路径，不用于 --offline-dir 或 --split-release。 |
| `--test-nfs` | 临时 NFS | 单机加一台 Worker 时启用 11 项完整验收，包含公网隔离、存储回收、K9s 和报告。旧完整包 roundtrip 中用于选择临时回环 NFS。分包重建自动验证 NFS。 |
| `--basic` | 常规扩容 | add-worker 或 add-master 仅做常规检查和扩容。已有业务、存储时避免启动临时 NFS。此项不能配合 --isolate、--test-nfs 或 --run-dir。 |
| `--nfs-deb` | 旧版可选 | 仅配合 --test-nfs 指定匹配固定摘要的 NFS 验收工具 DEB 绝对路径。通常用旧包内置工具。 |

### 旧版兼容　已有完整包的单机安装

只有已持有同版完整包并已独立核验的部署者才用这个例子。请使用包内原始入口，先进入校验后解压出的完整目录。新的四分包路线直接按 [第 6 节](#p06) 执行。

**Master · 旧版兼容示例，路径换成已有完整工作目录**

```bash
cd /opt/sealos-kit &&
  python3 -I -B -u k8s.py check --master-ip 192.168.7.10
```

**⚠ 执行前核对 · Master · 确认旧版预检通过、地址正确且仍是空机才执行**

```bash
cd /opt/sealos-kit &&
  python3 -I -B -u k8s.py install --master-ip 192.168.7.10
```

> **提示**　旧版 install 不写单机分包报告。验收、加节点继续使用原目录的 k8s.py。若旧版预检留下 /root/.sealos/logs，核实来源和内容后再处理，不能删除真实集群状态。

> **导航**　[联网预检示例](#p19)　·　[扩容、移除和删除参数](#p30)

<a id="p30"></a>

## 30　参数手册 · 加入、移除、预演和删除确认

下表用于已部署环境。表中的“必填”指相应操作需要，不能将这些参数全部同时传给一个命令。预演发现异常时先停下。

| 选项 | 何时用 | 填什么、会做什么 |
| --- | --- | --- |
| `--ips` | 增加必填 | add-worker 和 add-master 的目标私网 IPv4 列表。一次一台或多台，空格分隔，不得重复，不含原有节点。明确指定哪一个子命令就加哪一种角色。 |
| `--ip` | 移除必填 | remove-worker 只填一台待移除的 Worker 私网 IP。前面仍要用 --master-ip 指定首台 Master。 |
| `--plan` | 预演开关 | add-worker、add-master、remove-worker、reset、reinstall 和 roundtrip --single-then-expand 支持。可能暂存工具，不做正式变更。扩容预演需有现成 SSH 信任，不能同时传 --isolate、--test-nfs 或 --run-dir。 |
| `--dry-run` | 预演别名 | 仅 remove-worker、reset、reinstall 与 --plan 等价。扩容和 roundtrip 不接收此别名。 |
| `--expect-node-uid` | 删除必填 | remove-worker 正式移除及 roundtrip 传旧 Worker 的 Node UID，如 `"$WUID"`，从预演或已入群检查手填。重新加入后会变。 |
| `--expect-cluster-uid` | 身份保护 | reset、reinstall 正式删除和 roundtrip 填旧 kube-system 命名空间的 UID，如 `"$CUID"`。已有清理记录须保留原始 UID。扩容可填要保持的当前 UID，防止加错集群。 |
| `--prepare-rejoin` | 移除可选 | 限 remove-worker，在将更换部署密钥时准备限来源的两小时授权。普通永久移除不加。v1.11.0 分包重建自动处理。 |
| `--retire-key` | 可重复核对 | 仅和 --prepare-rejoin 合用。每次指定一个必须匹配的历史部署指纹。仍会自动识别同一 Master 的全部标准部署授权。不要填写主机或云登录密钥指纹。 |
| `--cancel` | 仅故障恢复 | 仅 remove-worker，已留未完成记录、删除尚未开始且成员与负载未变时，带原地址和原 Node UID 尝试撤销封锁。不能恢复已删节点。 |
| `--allow-storage-loss` | 高危开关 | 仅 reset、reinstall。默认有 PV/PVC 就拒绝。加上它允许带卷清理，可能丢失数据。本手册不启用。此参数不能跳过挂载或身份检查。 |

### 同样是 IP，为什么写法不同

| 命令 | 正确的目标写法 |
| --- | --- |
| 新装两台或检查原集群 | `--master-ip 192.168.7.10 --worker-ip 192.168.7.20` |
| 新增一台或多台 | `--master-ip 192.168.7.10 --ips 192.168.7.31 192.168.7.32` |
| 只移除一台 | `--master-ip 192.168.7.10 --ip 192.168.7.20 --plan` |

### 两个 UID 从哪里查

**Master · 只用于核对。先用节点内网 IP 对应到正确的节点名**

```bash
kubectl get ns kube-system -o jsonpath='{.metadata.uid}{"\n"}'
kubectl get nodes -o wide
kubectl get nodes -o custom-columns=NAME:.metadata.name,UID:.metadata.uid
```

> **注意**　第一个是整个集群的校验值，第二张节点表里的 UID 属于各自的节点。先与预演交叉核对，手动输入旧值。不要在删除命令里自动查询并传入“现在的 UID”，否则重放可能击中新建的集群。

> **导航**　[添加 Worker](#p14)　·　[移除 Worker](#p21)　·　[单 Master 重置](#p22)　·　[双机重建](#p23)

<a id="p31"></a>

## 31　参数手册 · 验收、K9s 和查看命令帮助

集群管理用原始 Master 的工具目录。`verify` 默认核对现有状态。网络和存储测试会创建临时资源，请在允许验证的环境运行。

| 选项 | 何时用 | 填什么、会做什么 |
| --- | --- | --- |
| `--smoke` | verify 可选 | 逐节点验证 Pod、Service DNS、Ingress 80/443 与 NodePort 30080/30443，检查 HTTP 响应及随机标记。创建并回收临时命名空间。 |
| `--k9s-ui` | verify 可选 | 检查真实 K9s 只读节点与 Pod 界面。适合能在终端单屏容纳目标的小集群。默认验收仅报告工具状态。 |
| `--test-nfs` | verify 可选 | 仅复验原有双机集群的临时 NFS，自动启用公网隔离与报告。须配合 --worker-ip，不能和 --smoke、--k9s-ui、--nfs-server、--nfs-share 混用。 |
| `--worker-ip` | verify --test-nfs 必填 | 填现有唯一 Worker 的 IPv4 私网地址。脚本核实节点身份，不会新增或移除节点。 |
| `--run-dir` | verify --test-nfs 可选 | 在正式维护目录外填写不存在的绝对路径。省略时使用脚本打印的任务目录。 |
| `--nfs-server` | 成对提供 | verify 或旧完整包 roundtrip 的专用 NFSv4.1 测试服务器 IPv4，如 `192.168.7.30`。所有待测节点必须可挂载。分包重建使用内置验收。 |
| `--nfs-share` | 成对提供 | 配合 --nfs-server，传导出目录的绝对路径，如 `/dedicated-test`，不能写成 IP:路径。测试会动态创建和清理临时卷。 |
| `--replace` | 补装可选 | 仅 install-k9s。允许备份并替换 `/usr/local/bin/k9s`，备份名带旧文件的摘要前 16 位。不加时遇到冲突就停下。 |
| `--help` | 全部命令 | 短写 `-h`。放在入口后列出命令，放在某个子命令后显示该命令的选项。只打印说明，不执行运维操作。 |

### 只补装或更新 K9s

先按 C1 选择原 APP。新装集群默认自带 K9s。仅在原部署缺少此工具且工作目录中保留了对应制品时才需要下面命令。

**⚠ 执行前核对 · Master · 不动 Kubernetes，不传 --replace 时遇版本冲突会停下**

```bash
python3 -I -B -u "$APP" install-k9s --master-ip "$MASTER"
k9s version --short
```

相同版本且摘要一致时复用。只有确认允许覆盖时，才在第一条末尾加 `--replace`，先核对备份位置。不要为了查看 Pod 就重装整个集群。

### 查看当前包究竟支持哪些参数

**Master · 在 A 或 C 已设置 APP 后执行，只查看用法**

```bash
python3 -I -B "$APP" --help
python3 -I -B "$APP" install --help
python3 -I -B "$APP" add-worker --help
python3 -I -B "$APP" verify --help
```

把第二行的 install 换为待查子命令。A 或 B 在安装前将 APP 换成 ENTRY。`--help` 会打印说明后退出，无需输入真实地址、UID 或指纹。本手册只列部署者入口，内部分发指令不需要人工调用。

### 根据哪些版本编写

- [项目首页](https://github.com/chenzhibin-246/sealos-k8s-addon/blob/v1.11.0/README.md)　·　[当前入口](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py)　·　[入口校验文件](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py.sha256)　·　[单机和双机实现](https://github.com/chenzhibin-246/sealos-k8s-addon/blob/v1.11.0/scripts/fresh.py)
- [v1.11.0 四个分包](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.11.0)　·　[v1.11.0 安装清单与校验文件](https://github.com/chenzhibin-246/sealos-k8s-addon/tree/v1.11.0/releases/v1.11.0)　·　[历史完整包说明](https://github.com/chenzhibin-246/sealos-k8s-addon/blob/v1.7.0/README.md#单台新主机安装)
- [OpenSSH 授权文件格式](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT)　·　[Rocky 密钥](https://rockylinux.org/resources/gpg-key-info)　·　[Python 命令行参数](https://docs.python.org/3/using/cmdline.html)

> **导航**　[重新选择部署路线](#p01)　·　[返回命令索引](#p26)
