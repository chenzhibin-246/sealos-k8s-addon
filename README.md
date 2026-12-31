# sealos-k8s-addon

[从零部署手册](docs/DEPLOYMENT.md) · [单机首装](#单台新主机安装) · [单机与常驻 NFS](docs/DEPLOYMENT.md#local-nfs) · [双机首装](#使用官方包自选版本) · [增加 Master 或 Worker](#扩容现有集群)

**Ubuntu 22.04 和 Rocky Linux 9.0 x86_64 单机共用一套命令。** 使用 `install --offline-dir` 安装集群，加上 [同一组存储参数](docs/DEPLOYMENT.md#local-nfs) 可完成 9 阶段首装，包含数据盘、NFS Server、默认 StorageClass 和 PVC 读写、卸载、只读重挂及归档验收。双机仍用 `fresh`，首台 Master 需 Ubuntu 22.04。

**新机安装**请从 [v1.11.0 Release](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.11.0) 取得 [k8s.py](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py)、四个分包和各自的 `.sha256`，共 10 个文件。直接使用[第 4 节的下载和校验步骤](docs/DEPLOYMENT.md#p04)，无需在目标机下载依赖或重打包。

**已备好 v1.10.1 介质**可复用 Sealos、Kubernetes 和插件三个归档以及对应的校验文件。请替换入口、Linux 依赖分包和两份同名校验文件。使用总清单时也要换成新版。已有集群可[单独补装或复验存储](docs/DEPLOYMENT.md#local-nfs)，请保留原安装目录。

[v1.11.0 部署手册 PDF](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos-k8s-addon-v1.11.0-deployment.pdf) · [手册 SHA256](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos-k8s-addon-v1.11.0-deployment.pdf.sha256) · [安装文件和校验清单](releases/v1.11.0/README.md) · [离线备料说明](DEVELOPMENT.md#jammy-media)

**客户只需操作一个文件 `k8s.py`，在首台 Master 上运行。** 不用登录 Worker 执行脚本。运行 `python3 k8s.py` 只会显示用法。按场景选一行即可，无需按表中顺序操作。

| 现在要做什么 | 使用的命令 | 需要哪些文件 |
| --- | --- | --- |
| 先判断一台新主机能否安装 | `check` | 裸脚本只查主机。带 `--offline-dir` 可连同四个分包预检 |
| 先安装一台可扩容的 Master | [`install --offline-dir /opt/offline`](#单台新主机安装) | 使用四个分包。只预检加 `--check-only`。旧完整工作目录仍可直接 `install` |
| 单机首装同时部署 NFS Server 和默认存储类 | [`install --offline-dir` 加 `--data-disk`](docs/DEPLOYMENT.md#local-nfs) | 数据盘、挂载路径、NFS 私网 IP 和存储类名称可配，格式化空盘需确认序列号 |
| 已有集群补齐 NFS 或接入现有共享 | [`setup-nfs`](docs/DEPLOYMENT.md#local-nfs) | 在原 Master 上单独操作，支持 `--check-only` 和本机 `--verify-rw`，无需重装集群 |
| 只检查两台新机 | `fresh --check-only` | 入口和 Worker 登录信息。带齐分包可检查制品和两端系统依赖 |
| 两台新机离线首装 | [`fresh --offline-dir /opt/offline`](#使用官方包自选版本) | 同一套四包和新 Worker 登录信息。也可分别指定归档 |
| 从 Release 取四个分包并首装 | [`fresh --split-release`](#从-github-获取四个分包) | 当前入口和新机登录信息。Master 访问不了 GitHub API 时自动改由 Worker 下载 |
| 从分包清空并重建专用双节点集群 | [`roundtrip --split-release` 或 `roundtrip --offline-dir`](#分包重建双节点集群) | 当前入口、旧集群与 Worker 的 UID、已核实的 Worker 主机指纹 |
| 使用旧版完整包安装 | [`fresh --archive`](#双节点新机一键离线首装) | 同一次构建的入口、完整包、校验文件及可信 SHA256 |
| 检查已有 Master 和 Worker | `check --worker-ip <Worker私网IP>` | 单文件，已配置本项目的部署密钥和主机信任 |
| 查看集群状态 | `verify` | 正式任务的 `sealos-kit/` 或旧完整目录。加 `--k9s-ui` 核对实际 K9s 只读界面 |
| 增加节点 | `add-worker` 或 `add-master` | 保留正式任务中整个 `sealos-kit/` 或旧完整目录。加 `--plan` 可预演 |
| 只补装 K9s | `install-k9s` | 增量包或完整包 |
| 移除 Worker | `remove-worker` | 正式任务的 `sealos-kit/` 或旧完整目录。先用 `--plan` 核对目标 |
| 仅清除 Ubuntu 单节点集群 | [`reset --offline-dir`](docs/DEPLOYMENT.md#p22) | 本版入口和本地四包，先预演，再按原 UID 删除。也可直接用原维护目录的 reset |
| 删除并重装 Ubuntu 单节点集群 | `reinstall` | 正式任务的 `sealos-kit/` 或旧完整目录。会删除旧集群 |
| 双机清理后先装单机再扩容 | [`roundtrip --single-then-expand --offline-dir`](docs/DEPLOYMENT.md#p23) | 专用双节点测试环境，用本地四包，一份总报告和四份子报告 |
| 用旧版完整包重建专用双节点测试集群 | `roundtrip` | `--archive` 使用本地完整包，`--version` 从 GitHub 下载。需要完整包 SHA256 和 NFS 验收方式 |
| 仅在联网机下载文件 | `download` | 单文件。不会修改集群 |

下文在首台 Master 使用 root 操作，示例地址需换成主机网卡实际配置的私网 IP。可用 `python3 k8s.py <命令> --help` 查看参数。发行包根目录只有一个 Python 文件。镜像、Chart、系统安装包和固定摘要的底层工具是配套数据，请保留目录结构。

## 先查主机条件

新机器先按空机检查。只有已经加入同一集群的节点才使用 `check --worker-ip` 或 `roundtrip`。如果预检报告 `FAIL`，先按对应处理建议修复，再执行同一条 `check`。空机仅有 IPv4 转发关闭的提醒时，安装会自动启用并复查。若后续需要双机重装，请选 Ubuntu 22.04 做首台 Master，Rocky Linux 9.0 可做 Worker。

安装器在首装前核对实际 Sealos 程序。完整包模式使用同一次构建的入口和完整包。目录模式允许独立替换 CLI 和 Kubernetes 镜像。若主机上已有其他版本，先核实它管理的集群，避免直接覆盖。`--version` 指本项目的 GitHub Release 版本。

Rocky 9 如提示 `NOKEY 350d275d`，先在对应主机执行 `rpm -V rocky-gpg-keys` 和 `gpg --show-keys --with-fingerprint /etc/pki/rpm-gpg/RPM-GPG-KEY-Rocky-9`。第一条需成功且没有差异，第二条显示的完整指纹需与 [Rocky 9 发布公钥](https://rockylinux.org/resources/gpg-key-info) 一致。获得系统信任库修改授权后，才可执行 `rpmkeys --import /etc/pki/rpm-gpg/RPM-GPG-KEY-Rocky-9`，随后重跑预检或加节点预演。如果系统公钥文件被修改、指纹不符、签名损坏或缺少签名，请停止，重新获取可信的发行版文件并校验。预检不会自动导入密钥或跳过验签。

```bash
# 新机或者已有 Master，仅检查本机
python3 k8s.py check --master-ip 192.168.7.10

# 已有集群，同时检查原 Master 和一个已入群的 Worker
python3 k8s.py check --master-ip 192.168.7.10 --worker-ip 192.168.7.20
```

- 检查系统与架构、Python、CPU、内存、磁盘、systemd、cgroup、swap、Cilium 内核配置、基础工具、主机名、IP、SSH、时间和转发状态。遇到 `FAIL` 时停止。请按输出处理后重试。`WARN` 需要核对，尤其是内核配置无法读取和存储空间偏少。
- 新机还要确认没有旧集群、运行时、残留网络和端口冲突。只有单文件时先检查基础条件。单机分包预检用 `check --offline-dir /opt/offline`，旧完整包仍在原目录内检查。扩容新节点请用 `add-worker --plan` 或 `add-master --plan`。
- 现有集群先核验身份。已有 K8s 和 containerd 运行时不会被当作新机残留。重装前核验主机资源，清理后在安装前再检查空机状态和端口。单独运行 `check` 不会执行清理、安装或加节点。
- 首次安装、扩容、重装和双节点重建都自动检查，无需人工串联检查脚本。单独的 `check` 不能代替对目标 UID、备份、工作负载以及数据删除范围的确认。

## 单台新主机安装

使用 Ubuntu 22.04 或 Rocky Linux 9.0 x86_64 专用空机，先确认 root 可通过私网 IP 公钥 SSH 自连。无需 Worker 地址、密钥或指纹。准备[同一套分包](docs/DEPLOYMENT.md#p04)，全部放入 `/opt/offline`，不用解压。在首台 Master 上换好私网地址。

```bash
MASTER=192.168.7.10
D=/opt/offline
ENTRY="$D/k8s.py"
(cd "$D" && sha256sum -c k8s.py.sha256) &&
  python3 -I -B "$ENTRY" install --help
```

带包预检共 6 阶段，等价于 `check --master-ip "$MASTER" --offline-dir "$D"`。脚本校验归档和两套依赖，按主机选择 APT 或 RPM/DNF，渲染四个 Chart。Rocky 9.0 缺少发行公钥 `350d275d` 时在临时 RPM 库独立验签、模拟事务，正式安装复核通过后才导入系统自带公钥。预检只保留报告和日志。

```bash
python3 -I -B -u "$ENTRY" install --master-ip "$MASTER" --offline-dir "$D" --check-only
```

下面的命令只安装集群和插件。**需要同时安装本地 NFS 时，改用下方的[存储方案](#ubuntu-与-rocky-单机配置常驻-nfs)，两种首装命令只选一种。** `--run-dir` 可以省略，默认在 `/opt/sealos-release` 下新建。指定路径必须是输入目录之外、父目录仅 root 可写、无软链接的全新绝对路径。不要复用预检目录。

```bash
RUN=/opt/sealos-release/master-$(date +%Y%m%d-%H%M%S)
python3 -I -B -u "$ENTRY" install --master-ip "$MASTER" --offline-dir "$D" --run-dir "$RUN"
```

- 正式安装只用本地文件。缺包、SHA256 错误、主机不合格、存在原集群或身份变化时停止。请给任务盘留出至少 5 GiB，另保证解包后 `/var/lib` 仍有 10 GiB 以上空间。预检验证 nft 和 systemd-run 条件。正式安装与验收默认临时隔离公网出口，支持无默认路由或单一 IPv4 默认出口，不支持 IPv6 默认路由。
- 依次执行 `preflight → hosts → archive → integrity → dependencies → install → verify → cleanup`。用 `sealos run --masters` 创建可调度的首台 Master，未启用 `--single`。检查 API 版本、etcd、TLS、组件、网络 6 次请求、K9s 只读视图、镜像和扩容密钥。单机验证 NFS CSI 注册，真实共享读写可在具备测试共享后用 [verify](#验收集群) 单独执行。
- 核对 `$RUN/report.md` 总结果 PASS、8 个阶段全部 PASS 且退出码为 0、隔离已撤销，节点为 Ready。故障先读 `state.json`、`hosts.log`、`master-check.log`、`install.log`、`verify.log` 和 `egress.log` 中对应的文件。已开始安装时先检查现场，按[故障恢复](#故障恢复)处理。

```bash
APP="$RUN/sealos-kit/k8s.py"
cat "$RUN/report.md"
python3 -I -B -u "$APP" verify --master-ip "$MASTER" --k9s-ui
kubectl --kubeconfig /etc/kubernetes/admin.conf get nodes -o wide
```

**单机到此完成。** 请保存整个正式任务目录，包括 `sealos-kit/official.lock`、`k8s.py`、镜像与 Ubuntu/Rocky 两套依赖。之后[增加 Master 或 Worker](#扩容现有集群)就使用这里的 `APP`，不重新安装。只保留下载目录里的脚本不足以扩容。

<a id="rocky-单机配置常驻-nfs"></a>

## Ubuntu 与 Rocky 单机配置常驻 NFS

两种系统使用下面相同的 Bash 命令。Ubuntu 使用离线 APT 预演，只有本机存储模式会安装 `nfs-kernel-server`、补齐缺少的 `xfsprogs` 和 `psmisc`。Rocky 沿用 RPM/DNF 流程，需事先具备磁盘工具。

以下 Bash 示例将独立整盘挂到 `/data/nfs-data/k8s_data`，仅授权本机私网地址，并用已有的 CSI 驱动创建默认 `nfs-client`。将变量换成当前主机的值。先查看预检输出，再核对云盘身份。

```bash
MASTER=192.168.7.10
D=/opt/offline
NFS=(--data-disk /dev/vdb --nfs-mount-path /data/nfs-data/k8s_data
     --nfs-server-ip "$MASTER" --storage-class nfs-client)
python3 -I -B -u "$D/k8s.py" install --master-ip "$MASTER" --offline-dir "$D" "${NFS[@]}" --check-only
```

**仅确认可清空的无签名新盘**才执行下一步。人工填写预检显示的序列号或 WWN，程序会重新检查设备并创建 XFS。已有匹配的 UUID 持久挂载请省略格式化参数。启用存储后正式报告应为 9/9。

```bash
read -r -p '已核对的新盘序列号或 WWN ' SERIAL
python3 -I -B -u "$D/k8s.py" install --master-ip "$MASTER" --offline-dir "$D" \
  "${NFS[@]}" --format-empty-disk "$SERIAL"
```

**已有集群**使用 `setup-nfs`。沿用上面的 `MASTER` 和 `NFS` 数组，把 `D` 指向已校验的新版入口目录。旧集群请保留原工作目录。Ubuntu 缺少服务包或磁盘工具时，将新版 Linux 分包及其 `.sha256` 与入口放在一起，或使用本版首装产生的 `sealos-kit/`。先预检，再按需补齐 RPC 挂载、`nfsdcld` 和 `nfs-idmapd`。首次配置新盘时按同样规则确认序列号。

```bash
python3 -I -B -u "$D/k8s.py" setup-nfs --master-ip "$MASTER" "${NFS[@]}" --check-only
```

**确认预检结果后**，用临时默认 PVC 复验读写、卸载、只读重挂和归档。识别到本项目的常驻 NFS 配置时，普通 `verify` 也会只读检查辅助服务、内核跟踪管道和 NFSv4 RPC。

```bash
python3 -I -B -u "$D/k8s.py" setup-nfs --master-ip "$MASTER" "${NFS[@]}" --verify-rw
python3 -I -B -u "$D/k8s.py" verify --master-ip "$MASTER"
kubectl get sc
```

默认不会重启已运行的 NFS 主服务。如果进程都已启动但仍缺少 `nfsd/cld`，按[空闲维护步骤](docs/DEPLOYMENT.md#nfs-recovery)核实后才考虑 `--restart-nfs-if-idle`。已有业务卷或客户端时先安排维护，不要删除业务资源来通过检查。

删除 PVC 时会把后端目录改名为 `archived-pvc-*`，仍占用同一块盘。已有外部 NFS 共享可使用 `--external-nfs`，只创建存储类。请查看[准备条件、参数、归档、扩容和失败恢复](docs/DEPLOYMENT.md#local-nfs)。

## 使用官方包自选版本

本节为两台新机的路线。单机也可使用下面的四个归档和同名校验文件，按[单机命令](#单台新主机安装)执行。在 **Ubuntu 22.04 x86_64 Master** 上运行一次 `fresh`。Worker 可用 Ubuntu 22.04 或 Rocky Linux 9.0 x86_64。两台都应是专用空机。脚本先检查两机和安装介质，再安装并验收，保留原有的 SSH 身份核验、出口隔离、Rocky 公钥检查和 15 阶段报告。更换 Sealos 或 Kubernetes 版本只需替换对应的官方归档及校验文件，无需重新打包。

将下列文件复制到 Master。**保留四个独立归档和同名校验文件，无需手工解压。只有 Kubernetes 集群镜像保留原始 .tar。**

```text
/opt/offline/
  k8s.py
  k8s.py.sha256
  sealos_5.1.1_linux_amd64.tar.gz
  sealos_5.1.1_linux_amd64.tar.gz.sha256
  kubernetes-v1.33.6.tar
  kubernetes-v1.33.6.tar.sha256
  k8s-addons-amd64.tar.gz
  k8s-addons-amd64.tar.gz.sha256
  linux-packages-amd64.tar.gz
  linux-packages-amd64.tar.gz.sha256

Linux 依赖包内部结构
  linux-packages/
    SHA256SUMS
    deb/*.deb                   Ubuntu 22.04 的 6 个主机依赖
    deb/nfs-server/*.deb        1 个 NFS 服务包和 19 个 Jammy 补充依赖
    rpm/*.rpm                   Rocky Linux 9.0 的 17 个主机依赖
```

1. 从 [Sealos 官方发布页](https://github.com/labring/sealos/releases) 选择 Linux amd64 CLI。保留原始 `sealos_X.Y.Z_linux_amd64.tar.gz` 文件名。安装器会核对 ELF 架构及包内程序返回的 `SealosVersion.gitVersion`。
2. 按 [Sealos 离线安装说明](https://sealos.cn/docs/advanced/k8s/getting-started/deploy-kubernetes) 获取单个带版本标签的 `labring/kubernetes:vX.Y.Z` 集群镜像。如果已有对应的 OCI tar，直接复制。只有镜像引用时可在联网 Linux 备料机用 `sealos pull "$IMAGE"` 和 `sealos save -o kubernetes.tar "$IMAGE"` 导出。镜像需为 linux/amd64、containerd、Sealos v1beta1 rootfs，使用 `sealos.hub:5000`。脚本读取 OCI 索引、配置及内部版本，并校验所有镜像层。
3. `k8s-addons-amd64.tar.gz` 只包含 Helm、Cilium、Ingress NGINX、Metrics Server、NFS CSI 的 Chart、配置、配套镜像和 K9s，共 15 个文件。`--addons-tar` 不接受旧完整包、增量包或带 DEB/RPM 的归档。
4. 单独提供 `linux-packages-amd64.tar.gz`，其中按 `deb/`、`rpm/` 分目录存放，包含 26 个 DEB、17 个 RPM 及 `SHA256SUMS`。脚本先核对文件位置、包头和内置 SHA256，再按目标主机的发行版、版本和架构选包。Ubuntu 用 `dpkg-deb` 和离线 APT 模拟，Rocky 用 `rpm`、`rpmkeys` 和离线 DNF 模拟。报告分别列出 Master 和 Worker 待处理的依赖。目录中的数量是备料数，具体安装项由两台主机的现状决定。
5. 从可信渠道核实入口、CLI、镜像和组件来源。对自行导出的镜像，在可信备料机传输前保存 `sha256sum kubernetes.tar > kubernetes.tar.sha256`。同名校验文件可写单行小写摘要或 `sha256sum` 标准输出。文件与目录须由 root 控制。双机 `fresh` 也可分别指定 `--sealos-sha256`、`--k8s-sha256`、`--addons-sha256`、`--packages-sha256`。两种方式同时提供时必须一致。组件内部文件和系统包始终逐项按内置摘要校验。

使用已验证的 Worker Ed25519 指纹设置 `WORKER_FINGERPRINT`，在 Master 准备 root 私有的初始登录密钥。IP 换成实际私网地址。加上 `--check-only` 可只运行前五阶段和清理，不安装、不导入公钥。

```bash
cd /opt/offline &&
sha256sum -c k8s.py.sha256 &&
python3 -I -B k8s.py fresh \
  --sealos-tar sealos_5.1.1_linux_amd64.tar.gz \
  --k8s-tar kubernetes-v1.33.6.tar \
  --addons-tar k8s-addons-amd64.tar.gz \
  --packages-tar linux-packages-amd64.tar.gz \
  --master-ip 192.168.7.10 --worker-ip 192.168.7.20 \
  --bootstrap-key /root/.ssh/worker-initial --host-fingerprint "$WORKER_FINGERPRINT"
```

`--sealos-tar`、`--k8s-tar`、`--addons-tar` 同时使用，文件可以来自不同目录。脚本会自动识别组件包旁的 Linux 依赖压缩包。也可用 `--packages-tar` 单独指定，已解压时改用 `--packages-dir linux-packages`。如果目录和压缩包并存，必须明确指定其一。明确指定时不会扫描其他 tar。传错类型、三个参数重复指向同一文件、混入未列出的组件或缺少系统包时会停止并写出修复提示。

**自动选择**时，将上面四个介质参数换成 `--offline-dir /opt/offline`。目录内保留一个 CLI 和一个 Kubernetes OCI tar，集群镜像也可以叫 `kubernetes.tar`。优先使用 `k8s-addons-amd64.tar.gz`，跳过 `sealos-overlay-amd64.tar`。旧目录可继续从 `sealos-addons-amd64.tar`、`sealos-kit-amd64.tar` 或 `sealos-kit/` 中择一读取锁定的配套文件。只有完整包时请使用该版本配套的入口与 `--archive`。

**兼容范围**按当前组件组合筛选。Sealos 5.x 稳定版至少 5.1.0，Kubernetes 稳定版 1.32–1.35。参考 [Sealos 兼容表](https://sealos.cn/docs/advanced/k8s/getting-started/deploy-kubernetes)、[Cilium 1.19.4](https://github.com/cilium/cilium/blob/v1.19.4/Documentation/network/kubernetes/compatibility.rst)、[Ingress NGINX](https://github.com/kubernetes/ingress-nginx#supported-versions-table) 和 [Metrics Server](https://github.com/kubernetes-sigs/metrics-server#compatibility-matrix)。脚本还会按目标版本渲染四个实际 Chart。[Kubernetes 1.35](https://kubernetes.io/blog/2025/12/17/kubernetes-v1-35-release/) 要求两机均启用统一 cgroup v2。范围检查通过后仍需以本次运行的验收结果为准。

| 遇到的错误 | 处理步骤 |
| --- | --- |
| 缺少归档或发现多个候选 | 用四个独立的归档参数指定所需文件，或整理目录后再扫描 |
| 系统包缺失、位置错误或摘要不符 | 恢复 `linux-packages-amd64.tar.gz` 和配套校验文件，执行 `sha256sum -c linux-packages-amd64.tar.gz.sha256`。不要混放 DEB、RPM 或自行更新清单 |
| 摘要、架构或版本冲突 | 回到可信来源核对原始包、标签和校验文件，重新复制。请勿按报错文件重新生成摘要来绕过校验 |
| 主机或依赖不满足 | 查看 `hosts.log`、`master-check.log` 和 `worker-dependencies.log`。按处理建议补齐模块、磁盘、权限或匹配的离线依赖，重新预检 |

目录模式仅读取 Master 本地文件，全程不回退到网络下载。任务目录内保留 `report.md`、`state.json`、`manifest.json` 和用于后续验收、扩容的 `sealos-kit/`。请保护该私有目录和其中的 `official.lock`。验收核对实际 API Server、双机 kubelet、containerd 与 CRI，并执行 K9s 只读视图和 NFS 跨节点读写测试。此入口用于首装，不会覆盖已部署集群。原始镜像之外的集群暂不支持用现有固定摘要的清理工具执行 `remove-worker`、`reset` 或 `reinstall`。

## 从 GitHub 获取四个分包

使用[v1.11.0 单文件入口](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py)，执行前用可信渠道提供的 SHA256 校验。`--split-release` 指定四个归档的发布版本。两台都是新机时，在 Ubuntu Master 上使用 root 执行以下命令。先通过 Worker 控制台运行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`，将独立核实的 `SHA256:…` 指纹存入 `WORKER_FINGERPRINT`。

```bash
python3 -I -B -u /opt/kit/k8s.py fresh \
  --master-ip 192.168.7.10 --worker-ip 192.168.7.20 \
  --bootstrap-key /root/.ssh/worker-initial --host-fingerprint "$WORKER_FINGERPRINT" \
  --split-release v1.11.0
```

- `fresh` 和分包 `roundtrip` 共用下载流程。入口先探测 Master 对发布 API 的访问。探测失败时自动通过已核验的 SSH 连接让 Worker 联网，下载后经内网回传。已知只有 Worker 能访问 GitHub 时可加 `--source-on-worker`。每个文件可在 GitHub 直链和官方 API 间切换。`--jobs` 取 1 到 64，默认 8。
- 入口内含 [v1.11.0](releases/v1.11.0/SHA256SUMS)、[v1.10.1](releases/v1.10.1/SHA256SUMS)、[v1.10.0](releases/v1.10.0/SHA256SUMS)、[v1.9.0](releases/v1.9.0/SHA256SUMS)、[v1.8.1](releases/v1.8.1/SHA256SUMS) 和 [v1.8.0](releases/v1.8.0/SHA256SUMS) 的分包摘要。只获取四个归档和四个同名校验文件。Worker 下载时先校验，Master 收到后再比对文件名、内容和可信摘要。发布页的旧入口不会替换当前程序。其他版本可用 `--release-checksums /opt/kit/SHA256SUMS` 指定已独立核实的本地清单，格式与上面的清单相同。请将清单放在 root 独占写权限的可信路径。
- 两机均无公网时换用 `--offline-dir /opt/offline`，并提前把四个归档及校验文件放到 Master。此模式不会联网回退。用 `fresh --check-only` 可仅检查两台空机与分包。已有集群需使用下文的显式重建命令。

## 双节点新机一键离线首装

本节使用旧版配套完整包。v1.11.0 请使用上面的[分包首装命令](#使用官方包自选版本)。

适用于两台专用空机。在 Ubuntu 22.04 x86_64 Master 上用 root 运行一次。Worker 支持同版 Ubuntu 或 Rocky Linux 9.0 x86_64。两机要有独立的主机名、私网地址和 machine-id，互通 SSH，满足下文的主机和内网端口要求。每台 `/var/lib` 至少留 10 GiB，Master 任务目录另需 5 GiB，Worker 的 `/var/tmp` 还要能暂存离线制品。若已有集群、运行时、部署密钥或未完成任务，请先核对现状。`fresh` 不会调用 `remove-worker`、`reset` 或 `reinstall`。

在 Master 的 `/opt/kit` 放好已验证的 `k8s.py`、`sealos-kit-amd64.tar` 和同名 `.sha256`。**入口和完整包必须来自包含 `fresh` 的同一次构建**，不能搭配旧版 v1.5.0 的完整包。无需手动解包。在 Master 准备一个已有权限登录 Worker root 的初始私钥，属主为 root，权限为 0600 或 0400。私钥留在本机。下面的 `KIT_SHA256` 是从可信渠道取得的完整包 64 位小写摘要，`WORKER_FINGERPRINT` 是从云控制台独立核实的 Worker Ed25519 主机指纹，格式为 `SHA256:…`。可在 Worker 控制台用 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 查看。

```bash
python3 -I -B /opt/kit/k8s.py fresh \
  --master-ip 192.168.7.10 --worker-ip 192.168.7.20 \
  --bootstrap-key /root/.ssh/worker-initial --host-fingerprint "$WORKER_FINGERPRINT" \
  --archive /opt/kit/sealos-kit-amd64.tar --sha256 "$KIT_SHA256" --isolate
```

- **仅预检**。在同一命令后加 `--check-only`，验证双机、包和依赖，随后清理暂存。不导入密钥、不追加授权、不实际启用出口规则、不安装。只查主机时还可去掉 `--archive` 和 `--sha256`。检查缺少的 Rocky 公钥时会报告 `NOKEY`，正式执行 `fresh` 时自动按下述规则修复。
- **离线或联网备料**。`--archive` 从不回退到联网下载。包在 Worker 上时增加 `--source-on-worker`，路径改为 Worker 端绝对路径，使用已核验的 SSH 连接回传。若需要从 GitHub 备料，用 `--version vX.Y.Z` 替代 `--archive 路径`，仍要提供 `--sha256`。只有 Worker 能上网时同样可加 `--source-on-worker`。下载发生在隔离之前。
- **公网限制**。正式执行默认开启 `--isolate`。两机需要 nftables、systemd-run 和可用的私网 SSH。只支持无默认路由或单一 IPv4 默认出口且无 IPv6 默认路由的主机。临时规则保留管理应答和内网访问，不能阻止内网代理代为访问公网。在阶段开始前、执行期间和结束时复测，退出时删除本轮规则和定时器。定时器在 45 分钟后兜底撤销，隔离失效将导致验收失败。
- **Rocky 自动修复**。仅正式首装遇到 `NOKEY 350d275d` 时，核对系统自带公钥文件的权限、发行包归属、完整性和[官方完整指纹](https://rockylinux.org/resources/gpg-key-info)。仅用该密钥在临时库验签所有 RPM，在系统 RPM 清单的独立副本上模拟安装。全部通过才持久导入该公钥，再复验系统签名并关闭外部仓库运行 DNF 测试事务。不会联网找公钥或跳过验签。密钥被改动、依赖冲突或签名异常时停止。

| 阶段 | 执行内容 |
| --- | --- |
| 1–2 `preflight`、`hosts` | 核验双机身份、空机状态、系统、CPU、内存、磁盘、内核、SSH、端口与 NFS 测试条件 |
| 3–5 `archive`、`integrity`、`dependencies` | 核对归档和入口摘要、镜像清单、Sealos 版本、K9s、NFS 工具及两机系统包，预演依赖安装 |
| 6–9 `install`、`trust`、`plan`、`add-worker` | 用 `--masters` 建立可扩容控制面，限定新部署公钥来源，预演并加入 Worker |
| 10–12 `check`、`verify`、`components` | 复查集群与节点 UID、K9s 两个只读视图、跨节点网络、控制面、插件和各节点运行镜像 |
| 13–15 `nfs`、`health`、`cleanup` | 临时 NFSv4.1 RWX 卷由 Master 写入、Worker 重挂读取并回收，复查 Ingress、事件、lvscare 和节点健康，清理临时资源 |

无需按阶段手动运行。控制台会显示任务目录 `/opt/sealos-release/run-…`。其中的 `report.md` 是验收报告，`state.json` 记录阶段、耗时、退出码和最终结果。保留该目录中的 `sealos-kit/` 供后续运维。出现失败时先查看报告、`hosts.log` 和相关阶段日志。脚本会尝试清理临时资源并保留已发生的安装和授权变更。若首节点或加入操作已开始，请按现状核实 `resume` 或 `finish-add` 的条件，避免重复执行首装。

## 旧版单机完整包兼容方式

已有同版完整包时才使用本节。新机优先使用上面的[四个分包](#单台新主机安装)。复制完整包和来自可信渠道的 SHA256 文件到目标机，在空目录解包。以下命令会自动检查并安装可扩容的单控制面集群。首台主机可调度工作负载，初始化使用 `--masters`，不启用 Sealos 的 `--single` 模式。

```bash
test ! -e /opt/sealos-kit &&
  sha256sum -c sealos-kit-amd64.tar.sha256 &&
  tar -xf sealos-kit-amd64.tar -C /opt &&
  cd /opt/sealos-kit &&
  python3 k8s.py install --master-ip 192.168.7.10
```

如果只检查完整包与主机，将最后一行的 `install` 换成 `check`。安装后保留完整目录用于验收、扩容和维护。

### 联网下载

纯离线目标机无需执行本节。联网备料机可按[统一下载清单](docs/DEPLOYMENT.md#p04)获取当前脚本、v1.11.0 四个分包及对应校验文件，也可用已核实的 `k8s.py` 逐个下载分包。将 `SHA256` 设为可信来源提供的该文件摘要。旧版完整包省略 `--asset`，旧版增量包使用 `--overlay`。

```bash
python3 k8s.py download --version v1.11.0 --asset k8s-addons-amd64.tar.gz --sha256 "$SHA256" --jobs 8
```

下载器优先使用 GitHub Release 直链，连接超时或 HTTP 错误时在直链和官方 API 间有限重试。API 路径核对版本、发布状态、附件来源和可用的摘要。所有路径检查发布校验文件、HTTPS 分段范围和合并后的完整摘要。校验冲突直接停止。单独使用下载器时，网络中断后在原目录重跑相同命令可续传。保留两倍归档大小的空间。目标主机离线安装不调用下载器。

## 适用范围

- 混合包面向 Ubuntu Server 22.04 和 Rocky Linux 9.0 x86_64。已实测 Ubuntu 首台 Master 和 Rocky 9.0 Worker。单机 reset/reinstall 的适用范围不变。使用 systemd、Python 3.9+ 标准库、Bash、OpenSSH 服务端和客户端、OpenSSL、curl、tar、iproute2、iptables、kmod、procps 和系统包管理器。要求 root 私钥登录 TCP 22，首台主机允许经私网 IP 连接自身。脚本不修改 sshd 策略。
- 所有节点均使用同一套主机检查，至少 2 核、2 GiB，实际运行全部组件应留出更多内存。关闭 swap，校准时间，检查 Cilium 内核能力，留足镜像、容器和日志空间。初装入口不会清除历史集群或修改云安全组。主动销毁集群请使用下文的 reset 或 reinstall。
- 使用彼此可达且与 Pod 段 `100.64.0.0/10`、Service 段 `10.96.0.0/22` 无冲突的 RFC 1918 IPv4。核对云 DNS 路由，特别是解析器位于 Pod 段内的环境。多网卡主机先确认默认路由、Kubernetes InternalIP 和准备使用的地址一致。
- 目标节点安装不需要访问公网。依赖包必须匹配目标系统镜像。最小化镜像可能缺少标准工具或其他传递依赖，先用 `check` 确认。保留主机已有的基础工具，不自动替换系统版本。

### 安装会做什么

1. 核对原始 20 项制品、K9s 归档、系统依赖、架构和本机 IP，拒绝已有集群、旧运行时或残留网络状态。先执行原始主机检查，再检查离线包，DEB 系统模拟依赖解析。
2. 从本地安装 conntrack、socat、nfs-common 及依赖。写入 `/etc/sysctl.d/99-sealos-k8s-preflight.conf` 启用 IPv4 转发，复检 NFS 客户端和主机端口。
3. 生成或复用专用 Ed25519 密钥 `/root/.ssh/id_sealos-install`。向本机 authorized_keys 追加带源地址限制的公钥，从本机主机公钥建立信任，严格验证 SSH 自连接。无需把个人云主机登录私钥放入包内。
4. 调用 v1.0.0 的 `install-k8s`，加载本地 ClusterImage 并创建 default 集群。核对 kube-system UID、Clusterfile、主机名和 machine-id。持久安装 Helm 和 K9s，保护 Clusterfile 权限。
5. 在 kubelet-config 和本机 kubelet 配置启用 `serverTLSBootstrap`。检查请求签名、签名者、申请人、组、用途、主题和 SAN，只审批本次目标节点的匹配申请。使用集群 CA 和节点 IP 验证 10250 证书。多份待批或额外 SAN 会阻止自动审批。后续轮换仍需运维审批。
6. 复用 `install-addons` 校验 Chart 和镜像、导入 containerd、安装四个插件。首节点允许调度。自动执行组件和网络验收。

| 组件 | 离线版本和设置 |
| --- | --- |
| Sealos / Kubernetes / Helm | 离线清单指定的 CLI（原始基础包为 5.1.1） / v1.33.6 / v3.21.0 |
| [K9s](https://github.com/derailed/k9s/releases/tag/v0.60.0) | v0.60.0，首台 Master 的终端管理工具，安装到 `/usr/local/bin/k9s` |
| Cilium | 1.19.4，Kubernetes IPAM，VXLAN，保留 kube-proxy |
| ingress-nginx | Chart 4.15.1，hostNetwork 80/443，NodePort 30080/30443 |
| metrics-server | Chart 3.13.1，保留 kubelet TLS 验证 |
| CSI Driver NFS | Chart 4.13.6。默认安装驱动和客户端。Ubuntu 和 Rocky 单机可加 `--data-disk` 部署常驻服务和默认存储类，已有共享可用 `--external-nfs` |

## 在已有集群上单独安装或升级 K9s

新建集群时 `install` 和 `resume` 会自动安装 K9s。它只在首台 Master 上运行，不创建 Kubernetes 工作负载、Service 或 RBAC，也不会随扩容分发至新节点。

已有本项目部署的集群可以使用新版增量包。将增量包及其校验文件放在首台 Master 的同一目录，执行以下命令。将示例地址改成首台 Master 的私网 IP。此命令会核对本机、Sealos 清单和集群 UID，无需原始镜像目录。它不会重启服务或重装 Kubernetes 和 Helm 插件。

```bash
sha256sum -c sealos-overlay-amd64.tar.sha256 &&
  workdir=$(mktemp -d /opt/sealos-tools.XXXXXXXX) &&
  tar -xf sealos-overlay-amd64.tar -C "$workdir" &&
  cd "$workdir/sealos-kit" &&
  python3 k8s.py install-k9s --master-ip 192.168.7.10
```

已安装同一版本且摘要一致时会复用文件。不同版本默认停止，确认需要替换后在上述目录执行 `python3 k8s.py install-k9s --master-ip 192.168.7.10 --replace`。脚本会先核验新程序的 SHA-256 和版本，保留旧程序为 `/usr/local/bin/k9s.bak-<摘要前16位>`，再原子替换。符号链接或其他安装路径需要先核实来源。不会改写用户的 K9s 配置。

```bash
k9s version --short
k9s --kubeconfig /etc/kubernetes/admin.conf --readonly -c nodes
```

使用 `:pods` 查看 Pod，`:nodes` 查看节点，`:q` 退出。`--readonly` 用于限制本次界面的写操作。示例使用管理员凭据，给其他用户使用时请提供符合其权限的 kubeconfig。

## 扩容现有集群

单机四分包首装后建议按[保留集群加节点](docs/DEPLOYMENT.md#p14)操作。从本版正式 `sealos-kit/k8s.py` 给专用单机集群第一次加一台 Worker 时，脚本默认执行完整验收。可显式指定 `--expect-cluster-uid`、`--isolate --test-nfs --run-dir`。公网限制覆盖原 Master 和目标节点，保留私网和管理回包。预演时只用 `--plan`，正式命令再加这些运行选项。

完整验收记录扩容前后的集群、Master、证书及控制面容器身份，加入期间采样 API，核对 K9s、双向网络、Ingress、指标、镜像和 NFS。临时 RWX 卷由 Master 写入、Worker 重挂读回，最后回收。请保存 `report.md`、`report.tar.gz`、`report.tar.gz.sha256`。若已加入成功但验收失败，请检查现场，勿重复执行加入。

完整验收仅限无业务和持久卷的专用测试集群。已有业务可选 `--basic` 执行常规扩容，跳过临时隔离、NFS 和独立报告。其他规模的扩容可加 `--isolate` 或 `--run-dir` 生成基础报告，只限制原首台 Master 和新增主机。`--basic` 和 `--plan` 都不能与隔离、NFS 或报告选项混用。

只在原始 Master 上运行。保留 `/root/.sealos/default/Clusterfile`、`/var/lib/sealos`、`/var/lib/sealos-k8s-setup`、部署密钥、`/etc/kubernetes/admin.conf` 和正式任务目录（或旧完整包目录）。已有旧流程建立的集群须具备匹配的 cluster.uid、正常的四个组件及已启用的 kubelet 服务端证书引导。

### 新节点准备

- 每台新主机使用唯一的主机名、machine-id 和私网 IP。确认节点间 TCP 22、6443、10250、镜像仓库 TCP 5000、Cilium VXLAN UDP 8472 等所需通信。Master 间还需 etcd TCP 2379/2380。按实际拓扑检查防火墙、Cilium 健康检查和验收流量，仅对受信内网开放所需端口。
- 将首台 Master 的 `/root/.ssh/id_sealos-install.pub` **公钥**经可信渠道配置到新节点 root 的 authorized_keys，建议限制源地址为首台 Master。保留原有登录方式。用云控制台核验新主机 Ed25519 公钥，将核验过的 `IP ssh-ed25519 公钥内容` 添加到首台 Master 的 `/root/.ssh/known_hosts`。不要把私钥或 admin.conf 手工分发给新节点。
- 增加 Master 前确认 etcd 健康并按现有流程备份。单控制面存在单点故障，通常从 1 台扩到 3 台。增加 Worker 只增加工作负载容量。生产高可用还需验证 API 入口、镜像仓库和节点故障切换。

### 混合系统和首次 SSH 授权

使用首装任务保留的 `sealos-kit/` 工作目录或含两套依赖的旧完整包。脚本逐台核对目标机 `ID`、`VERSION_ID` 和架构，再传输对应目录及固定摘要的镜像。Ubuntu 22.04 使用 DEB，Rocky 9.0 使用 RPM。版本或架构无对应包时停止。已建立 SSH 信任的节点直接执行下一节命令。

如果新主机还没有部署公钥，可在首次加入时提供 Master 本机已有的初始登录密钥路径和经云控制台独立核对的主机指纹。下例中指纹须替换为在新机控制台执行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 得到的完整 SHA256 指纹。初始密钥必须属于 root 且其他用户无访问权限。这两个参数只用于单台新机，不能与 `--plan` 同用。

```bash
python3 k8s.py add-worker --master-ip 192.168.7.10 --ips 192.168.7.20 \
  --bootstrap-key /root/.ssh/cloud-login --host-fingerprint 'SHA256:替换为核实过的指纹'
```

核验通过后记录主机身份，仅在现有授权文件中追加限首台 Master 来源的部署公钥。保留原有 SSH 登录方式。首次授权完成后，即使后续预检失败，信任和公钥也保留供重试使用。新 Worker 加入后脚本会核对 Sealos 自动写入的 `/root/.kube/config`，仅清除与本集群管理员文件摘要完全相同的副本。未知配置会阻止操作。失败中断时也应检查目标机是否留下该文件。

### 执行命令

在原 Master 上进入正式安装的 `$RUN/sealos-kit/`，旧版完整包使用原解压目录。核实 `kube-system` UID 与原报告一致后再扩容。`--ips` 后接一个或多个以空格分隔的地址。`--plan` 会向每个新节点临时传输约 1.1 GiB 离线制品，执行主机检测和依赖模拟，随后清理暂存目录，不安装软件或执行加节点命令。

```bash
FIRST=192.168.7.10
cd "${RUN:?请先设置原正式任务的 RUN 路径}/sealos-kit" &&
  kubectl --kubeconfig /etc/kubernetes/admin.conf get ns kube-system -o jsonpath='{.metadata.uid}{"\n"}'
```

预演增加 Worker。

```bash
python3 k8s.py add-worker --master-ip "$FIRST" --ips 192.168.7.20 --plan
```

确认预演成功后增加 Worker。

```bash
python3 k8s.py add-worker --master-ip "$FIRST" --ips 192.168.7.20
```

确实需要增加控制面时，单独预演两台新 Master。

```bash
python3 k8s.py add-master --master-ip "$FIRST" --ips 192.168.7.11 192.168.7.12 --plan
```

核实预演结果并备份后再增加两台 Master。

```bash
python3 k8s.py add-master --master-ip "$FIRST" --ips 192.168.7.11 192.168.7.12
```

脚本检查集群 UID、Sealos 版本和本地镜像、现有节点角色、etcd 健康、全部目标地址及机器身份。所有目标通过预检后才准备主机。Worker 使用 `--nodes`，Master 使用 `--masters`。加入时监测远端 containerd，导入插件镜像并核对 12 个引用，避免依赖公网拉取。加入后检查角色、kubelet TLS、DaemonSet、Metrics 及 etcd 投票成员，在首台 Master 与新节点之间双向调度临时工作负载，验证 Pod、Service DNS、Ingress 和 NodePort 的 HTTP 及 HTTPS 路径。扩容不调用初装或单节点插件安装流程。完成后再查 `kube-system` UID 应保持不变，`kubectl get nodes -o wide` 应显示新增的 Ready 节点及对应角色。

新节点按本机可用的非回环解析器选择 `/run/systemd/resolve/resolv.conf` 或 `/etc/resolv.conf`。需要变更时先备份到 `/var/lib/kubelet/config.before-sealos-<摘要>.yaml`，只重启新节点 kubelet。不会把 Rocky 的路径写回集群 ConfigMap。升级 kubeadm 后请复核本地路径。Worker 自动设置 `node-role.kubernetes.io/worker` 标签。

### 移除一个空闲 Worker

仅支持本项目的专用节点。运行中的 Sealos 必须与经验证的离线清单一致，并配套 Cilium、kube-proxy IPVS、lvscare。操作会卸载该节点的 Kubernetes 和 containerd，清理节点运行时数据、CNI、BPF 和集群网络。保留 SSH 授权、系统依赖和基础转发配置，便于用原来的 `add-worker` 命令再次加入。不会删除云主机或清除 Master。先迁出业务并确认数据安全。

```bash
python3 k8s.py remove-worker --master-ip 192.168.7.10 --ip 192.168.7.20 --plan

# 将示例 UID 替换为预演显示、已核对的目标 Node UID
python3 k8s.py remove-worker --master-ip 192.168.7.10 --ip 192.168.7.20 \
  --expect-node-uid 11111111-1111-1111-1111-111111111111

# 需要重新加入时执行
python3 k8s.py add-worker --master-ip 192.168.7.10 --ips 192.168.7.20
```

- 预演只暂存校验工具并检查身份和范围，不封锁节点。确认参数用 **Node UID**，节点重加后会变化。旧命令不能重放。
- 脚本检查 Kubernetes 和 Sealos 清单、CA、机器身份、etcd、挂载和网络范围。目标只能有配套的四个 DaemonSet 和 lvscare 静态 Pod。遇到业务 Pod、目标卷挂载、集群本地 PV、NFS 挂载、其他运行时或无法确认的网络状态会停止。脚本不强制驱逐或删除用户数据卷。
- 先 cordon、drain 并再次核对，随后仅调用 `sealos delete --nodes`。确认两侧清单已一致移除目标后才清理残留并验收剩余节点。Rocky 旧版 nft 的兼容处理仅限 IPVS 已清空、没有原生 kube-proxy 表且报错符合已知版本问题的情况，收尾仍检查规则、接口和 BPF。
- 若保留 `/var/lib/sealos-k8s-setup/remove.pending.json`，先检查节点、Clusterfile 和日志。两侧都已移除时用原命令继续收尾，不重复调用删除。若删除尚未开始、成员与工作负载均未变，在原命令末尾增加 `--cancel` 核验并恢复调度。若只完成部分步骤，保留现场，切勿手工删除任务记录或使用全局 reset。

### 从本地四分包清理或重建

**删除会丢失旧集群。先备份并确认主机和 UID。** 只剩 Master 时，[四分包卸载](docs/DEPLOYMENT.md#p22)可使用 `k8s.py reset --offline-dir`，先加 `--plan`，核实后改为 `--expect-cluster-uid`。无需手工组装工具目录，分包、临时清理工具和验收报告分别管理。

需要对可清空的原 Master 和 Worker 做[单机首装再扩容回归](docs/DEPLOYMENT.md#p23)时，使用 `roundtrip --single-then-expand --offline-dir`，提供旧集群和 Worker 的 UID、两台私网 IP 和可信 Worker 主机指纹。加 `--plan` 只做四阶段预演。正式运行会在双机预检通过后限制公网出站，移除 Worker、重置 Master、单机首装、轮换部署密钥并重新加入 Worker。主报告有 10 个阶段，另存清理、空机预检、单机与扩容报告。只在重建时换集群 UID，后续扩容须保持这个新 UID。运维入口保存在 `single/sealos-kit/k8s.py`。原双机 15 阶段命令保持兼容。

`remove-worker --prepare-rejoin` 在移除前核对原 Master 的标准部署指纹清单，重加时先确认当前密钥可登录，再回收匹配的旧授权和两小时临时授权。主机身份密钥和普通登录授权保留。Rocky 上若卸载时内核暂时占用 Kubernetes ipset，脚本只在 IPVS 已空且不存在原生集群表时做有限重试。持续失败会保留移除记录，按上文处理。

## 验收集群

```bash
# 只读检查
python3 k8s.py verify --master-ip 192.168.7.10

# 额外按节点验证 Pod、Service DNS、Ingress 80/443 和 NodePort 30080/30443
python3 k8s.py verify --master-ip 192.168.7.10 --smoke --k9s-ui
```

`verify` 报告首台 Master 上的 K9s 安装状态，旧集群未安装 K9s 时仍能继续验收。可选的 `--k9s-ui` 会在隔离的只读伪终端核对节点和系统 Pod 名称，适用于能在单屏显示全部目标的小集群。它检查 API、主机身份、全部节点 Ready、kubelet 服务端证书、控制面静态 Pod、etcd 成员和端点、Helm 版本、关键工作负载、CSI 注册、首台 Master 的插件镜像和每台节点的实时指标。`--smoke` 使用已有镜像和 `imagePullPolicy: Never`，要求返回 HTTP 200 及本轮随机标记。测试会创建并清理独立的 `sealos-test-*` 命名空间。若被强制中断，核对输出中的命名空间再清理。默认网络测试不涉及持久卷读写或真实业务流量。

若已有供测试使用的 NFSv4.1 可写共享，且所有节点都能挂载，执行以下可选验收。服务端需要允许匿名非 root 用户写入动态创建的目录。

```bash
python3 k8s.py verify --master-ip 192.168.7.10 \
  --nfs-server 192.168.7.30 --nfs-share /test
```

测试使用独立的随机命名空间和 StorageClass 创建 32 MiB RWX PVC。Master 写入后删除原 Pod，逐台 Worker 重挂读取同一标记。没有 Worker 时在 Master 重挂。完成后核对 PV 回收并清理测试资源。中断时按输出的 sealos-csi-* 名称核对回收情况。使用系统服务运行测试时脚本显式指定管理员 kubeconfig。

### 双机扩容后独立复验 NFS

在本版分包首装保留的 `sealos-kit/` 内运行。限一台 Master 和一台 Worker 的空闲专用集群。复验会临时限制两机公网出站，并动态申请和回收一个 32 MiB RWX 测试卷。无需重装或重新加入节点。

```bash
python3 -I -B -u k8s.py verify --master-ip 192.168.7.10 \
  --worker-ip 192.168.7.20 --test-nfs \
  --run-dir "/opt/nfs-verify-$(date +%Y%m%d-%H%M%S)" </dev/null
```

查看本次目录 `report.md` 的 5 项结果。`nfs.json` 记录调度主机、标记摘要和回收结果。写入与读回 Pod 都须正常退出。该测试使用回环 NFSv4.1 和 SSH 隧道，业务共享另按[存储验收步骤](docs/DEPLOYMENT.md#p18)核验。

## 一键清理和离线重装

**两个操作都会删除整个集群、工作负载、证书和 etcd 数据。重装后旧 kubeconfig 失效。** 适用于本项目部署的 Ubuntu 22.04 amd64 专用单 Master 主机，要求 API、SSH 自连接、Cilium 和 kube-proxy 在清理前可用。已有多个节点时拒绝执行。请事先备份需要保留的数据。

在首台 Master 的正式任务目录 `$RUN/sealos-kit/` 或旧完整解压目录操作，使用 root。先预演，核对目标 IP、kube-system UID、存储数量和拟卸载的依赖。预演会临时复制并验证卸载工具，不删除集群。将示例 IP 和 UID 替换为此次确认的值。以下两条执行命令**二选一**。若使用旧完整目录，下面的 `cd` 改为原解压目录。

```bash
cd "${RUN:?请先设置原正式任务的 RUN 路径}/sealos-kit" &&
  python3 k8s.py reset --master-ip 192.168.7.10 --plan
```

只清理。完成后保留离线包，若要重新执行分包首装，请使用原始四包目录并指定全新任务目录。

```bash
python3 k8s.py reset --master-ip 192.168.7.10 --expect-cluster-uid 11111111-2222-3333-4444-555555555555
```

从正在运行的旧集群直接重装。预演可用 `reinstall --master-ip 192.168.7.10 --plan`。新集群验收成功后会显示新旧 UID。

```bash
python3 k8s.py reinstall --master-ip 192.168.7.10 --expect-cluster-uid 11111111-2222-3333-4444-555555555555
```

- 执行时必须传已核对的原始 UID。不要在命令中动态读取当前 UID，否则误重放命令可能删除新集群。存在 PV 或 PVC 时默认停止。仅在核对外部存储、备份和回收策略并接受数据丢失后，才可额外传 `--allow-storage-loss`。脚本不会擦除外部 NFS 服务端。存在活动 NFS 挂载时仍需先安全卸载。
- 使用当前完整包内的镜像、Chart、系统依赖和 K9s。可将本版本增量包校验后解压，复用已有的同版原始制品目录。保留活动交付目录及原始归档，避免把制品放到待清理路径中。
- 清理前检查集群身份、节点数、离线摘要、容器数据、IPVS、挂载、网络命名空间及 APT 模拟结果。暂存并核验已固定版本的 kube-proxy、Cilium 和 ipset 工具。检测到其他运行时、非集群服务或未知数据时停止，需人工核实归属。
- 原始 reset-k8s 确认 Sealos 已完成卸载后，自动处理已知残留。清理 CNI、BPF、IPVS、集群专用规则、容器和日志目录、Kubernetes 配置、Sealos 状态、包内 CLI、部署专用 SSH 记录。保留登录凭据和 K9s 用户设置。仅恢复本流程明确管理的主机项，不重装操作系统。
- 新安装在 `/var/lib/sealos-k8s-setup/host-before.json` 记录原有依赖、工具和转发及临时端口范围。旧版无记录时根据 APT 历史和本地包版本判断 6 项依赖的归属，没有依据则保留。旧版默认按专用主机处理同版工具和部署密钥，恢复 IPv4 转发关闭以及临时端口范围 32768–60999。
- 只有清理验收成功才进入正常的离线 install。若卸载后仍留有 `/var/lib/sealos-k8s-reset/pending.json`，排除报错后以相同 IP 和原 UID 重试原命令，脚本只继续清理已确认卸载的集群，禁止重复调用 Sealos reset。若已进入新集群安装且留下 bootstrap.pending.json，请按下文使用 resume。不要删除锁文件或跳过身份检查。

## 一条命令重装并验收双节点测试集群

**此操作会删除原集群、etcd 数据和旧部署密钥。** 只用于本项目管理的专用测试环境。首台 Ubuntu 22.04 Master 和一个 Worker 均须 Ready，主机之间的 SSH 信任及部署密钥须有效。支持 Rocky Linux 9.0 Worker。发现额外命名空间、业务工作负载、PV、PVC、StorageClass 或未完成的操作会中止。检查仅覆盖脚本识别的资源，运行前请确认没有需要保留的数据，操作期间不要并发变更集群。

先运行 `python3 k8s.py check --master-ip 192.168.7.10 --worker-ip 192.168.7.20` 核实双机条件和 UID。以下示例会删除原集群，请将示例 IP 和 UID 换成已经核对的实际值。不要在重建命令里动态读取 UID。准备至少 5 GiB 任务空间，Master 的 `/var/lib` 重装前至少留 8 GiB 空闲，镜像和日志另留余量。任务目录须在清理范围外。

### 分包重建双节点集群

**此命令会移除 Worker、清空 Master 并重建集群。** 先按上文核实旧 UID，从 Worker 控制台核实主机指纹。使用新版入口，Master 任务目录至少留 10 GiB，Worker 的 `/var/tmp` 至少留 5 GiB。两机还需满足空机安装的磁盘要求。请选择 root 私有、全新、位于清理范围外的任务目录。重置仅支持清理工具已验证的原始 Kubernetes 镜像，不用于升级业务集群。

```bash
python3 -I -B -u /opt/kit/k8s.py roundtrip \
  --master-ip 192.168.7.10 --worker-ip 192.168.7.20 \
  --expect-cluster-uid 11000000-0000-0000-0000-000000000000 \
  --expect-node-uid 22000000-0000-0000-0000-000000000000 \
  --host-fingerprint "$WORKER_FINGERPRINT" \
  --split-release v1.11.0 --run-dir /opt/sealos-release/rebuild-01
```

1. 准备时先核对双机、旧 UID、主机指纹、工作负载和存储，再按[分包下载规则](#从-github-获取四个分包)取文件。也可将 `--split-release v1.11.0` 改为 `--offline-dir /opt/offline` 使用本地四个分包。入口在任务目录保留私有副本。移除前先检查 CLI、OCI、Chart、重置范围和两端离线依赖。
2. 预演移除，通过后限制两机公网出口并复核身份。依次执行 `remove-worker --prepare-rejoin`、`reset --plan` 和 `reset`。这些操作及下载计入整个任务的耗时，发生在首装的 15 个阶段之前。
3. 在同一进程内进入 `fresh --offline-dir`，全程使用已校验的分包。检测 Sealos 版本时用临时 HOME，保留空机检查。入口会验证限时 SSH 凭据、目标地址、机器身份和指纹，先确认新部署密钥可登录，再回收临时凭据和自动核实的旧部署授权，然后预演并重新加入 Worker。无需移动密钥。单独分步执行 `remove-worker --prepare-rejoin` 和 `reset` 后，运行 `fresh` 时省略 `--bootstrap-key` 即可使用有效凭据。新机仍需提供初始密钥。
4. 入口核对新集群、节点 UID 和 CA 轮换，验证 K9s、集群组件、网络及内置 NFS 跨节点读写和回收，最后解除临时隔离。检查任务目录内的 `report.md`、`state.json`、`manifest.json` 和 `egress.log`。仅在总结果和全部阶段均为 PASS 时认定成功。失败后先核实任务日志、现存节点和授权状态，切勿直接重复删除命令。

### 使用旧版完整包重建

**本地离线重建**　将同一构建的 `k8s.py`、`sealos-kit-amd64.tar` 和 `sealos-kit-amd64.tar.sha256` 放在首台 Master。在可信渠道核实脚本及完整包 SHA256，把后者存入环境变量 `SHA256`。不用手动解包或配置软件源。

```bash
python3 -B -u k8s.py roundtrip \
  --master-ip 192.168.7.10 --worker-ip 192.168.7.20 \
  --expect-cluster-uid 11000000-0000-0000-0000-000000000000 \
  --expect-node-uid 22000000-0000-0000-0000-000000000000 \
  --archive /opt/sealos-kit-amd64.tar --sha256 "$SHA256" \
  --isolate --test-nfs
```

**联网下载重建**　只需把上面的 `--archive /opt/sealos-kit-amd64.tar` 换为 `--version "$VERSION" --jobs 8`。两个来源互斥，联网模式保留 GitHub 直链和 API 自动切换。

如需断开 SSH 后继续，在同一条命令的 `python3` 前加上 `systemd-run --working-directory="$PWD" -p StandardInput=null -p Restart=no`。用 `journalctl -u <输出的单元名> -f` 查看进度。以任务目录中 `state.json` 的最终结果为准。

1. 先核验节点身份、工作负载和卷，再检查 Master 与 Worker。保留 15 个阶段名称。使用本地包时，`download` 阶段只复制归档并核对同名校验文件和可信 SHA256。支持绝对或相对路径，拒绝链接、增量包及与入口不一致的单文件。任何校验失败都在移除前中止，没有在线回退。
2. 检查镜像、K9s、系统依赖和 NFS 工具。复检主机及 Worker 暂存空间并执行移除预演。`--archive --isolate` 先核实目标，再在第 1 阶段前对两台机器设置临时 nftables 规则，第 7 阶段复验。通过默认网卡的公网主动连接受限，保留私网、集群网络和入站管理连接的应答。第 15 阶段结束后复测，最后撤销规则和 45 分钟兜底定时器。检测结果见 `egress.log`。要求单一 IPv4 默认出口、无 IPv6 默认路由、systemd 和 nft。此功能不隔离私网代理。联网模式从第 7 阶段开始隔离。
3. 依次执行 `remove-worker --prepare-rejoin`、`reinstall` 和 `add-worker`。核验原控制面、限时重加授权、新集群 UID、新 CA、节点身份变更和 SSH 密钥轮换。移除前用目标 Node UID、节点名和静态 Pod 哈希锁定 lvscare 日志。确认节点移除且运行时已停止后，只清理对应容器的编号日志、轮转日志和指向它们的专用链接。预演只检查。其他 Pod 日志保留。本地验收还要求新 lvscare 就绪且重启计数为 0。
4. 运行 `verify --smoke --k9s-ui`，核对真实 K9s 节点及 Pod 界面、Pod IP、DNS、Ingress 和 NodePort。检查 etcd、API、证书、运行时、Sealos 仓库鉴权、Helm、Cilium/Hubble、CSI 注册、Metrics Server 和 Pod 指标覆盖。
5. 组件检查成功后才执行 NFS 动态供给。Master 写随机标记，删除写入 Pod，Worker 重新挂载并读回。检查回收、最终节点健康、事件、包内文件完整性及清理结果。NFS 直接依赖当前进程已完成的阶段，无需等待整个任务退出。

### NFS 验收方式

- `--test-nfs` 默认使用完整包内置的 Ubuntu Jammy amd64 `nfs-kernel-server=1:2.6.1-1ubuntu1.2`，先校验 SHA256，再临时解包。不会安装常驻服务。也可用 `--nfs-deb /绝对路径/包.deb` 指定同一文件。仅在旧版多文件包的 `--version` 联网模式下兼容原有 APT 备料。本地模式下缺少工具或摘要不符会在清理前停止。
- Master 须支持 nfsd、mount/net 命名空间及 socat，Worker 的 SSH 服务须允许仅回环地址的反向端口转发，两端均需空闲的 TCP 2049 且无现有 NFS 挂载。临时服务通过回环和 SSH 隧道进行跨节点 CSI 验收，结束后检查导出目录、监听和挂载。此模式不验证外部存储设备。
- 要测试真实后端，请将 `--test-nfs` 替换为 `--nfs-server 192.168.7.30 --nfs-share /dedicated-test`。使用两端都能访问并允许动态创建和删除子目录的专用 NFSv4.1 共享。

### 查看结果及处理失败

只读的 Kubernetes API 查询遇到连接超时或连接重置时，最多额外尝试 3 次，分别等待 1、2、4 秒。写操作和权限错误不自动重试。重试后仍必须取得并验证真实结果。主进程重试计数写入报告，阶段异常记录失败的查询和尝试次数。

入口打印本轮绝对目录，默认为 `/opt/sealos-release/run-<随机值>`。也可用 `--run-dir` 指定仅 root 可写的父目录下全新绝对路径。每次运行独占执行锁，标准输入关闭。任务目录保留完整包、解包后的 `sealos-kit/`、文件清单 `manifest.json`、两端检查明细 `hosts.log`、分阶段日志，以及每个阶段原子更新的 `state.json` 和 `report.md`。日志和报告包含内部地址等环境信息，请限制访问。

只有所有阶段和清理都通过才返回 0 并报告 `PASS`。普通异常会写入失败阶段和退出码，跳过后续业务步骤并尝试清理临时设施。异常断电、强制杀进程等情况可能留下 `RUNNING`。这时请先核实主机、日志、限时凭据和集群实际状态。重装没有自动回滚，脚本不会复用旧任务目录、自动放宽存储检查或重放已执行的销毁步骤。

联网下载模式兼容 v1.4.0 的多文件完整包。使用本地 `--archive` 时须提供与入口同一构建的单文件完整包。

## 故障恢复

| 场景 | 处理方式 |
| --- | --- |
| 预检、依赖或 SSH 准备失败 | 修复报错，确认主机仍为空白，再执行原命令 |
| 首节点安装中断且存在 bootstrap.pending.json | 排查日志后执行 `python3 k8s.py resume --master-ip 192.168.7.10`。已有 install.pending 时原脚本只继续确认控制面，已有 cluster.uid 时跳过初始化。续装可再次执行 Helm upgrade |
| 扩容中断且存在 add.pending.json | 先核查 Clusterfile、`kubectl get nodes -o wide`、`kubectl get csr` 和 etcd。确认所有目标已正确加入且保留暂存目录后，运行 `python3 k8s.py finish-add --master-ip 192.168.7.10` 重试镜像导入、证书处理和验收 |
| 只有部分目标加入，或 Sealos 与 Kubernetes 清单不一致 | 停止自动化，保留状态和日志，按实际成员状态处理。脚本不会自动 reset、回滚 etcd 或重复执行 add |

## 增量包复用原有镜像

新版增量包包含单文件入口、README 和 K9s 官方归档，Linux 依赖单独交付。首装使用[分包方式](#使用官方包自选版本)。以下仅用于复用原有镜像进行验证，确保 `/opt/sealos-kit` 尚不存在。

```bash
test ! -e /opt/sealos-kit &&
  sha256sum -c sealos-overlay-amd64.tar.sha256 &&
  tar -xf sealos-overlay-amd64.tar -C /opt &&
  ln -s /opt/sealos-k8s-offline /opt/sealos-kit/sealos-k8s-offline &&
  cd /opt/sealos-kit &&
  python3 k8s.py verify --master-ip 192.168.7.10
```
