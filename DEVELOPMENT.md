# 开发与交付

源码按职责维护，客户操作入口统一为项目根目录的 `k8s.py`。它只需 Python 标准库。运行时代码、内部 Shell 辅助程序和组件摘要清单都在同一文件内。主机探针经已验证的 SSH 连接从标准输入执行。新节点暂存、移除和重加也使用同一文件。保留内部命令以兼容旧版任务，客户无须直接运行。不要手工修改生成物。

更新内部模块后，重新生成入口并验证一致性。

```bash
python3 -B scripts/singlefile.py -o k8s.py.new &&
  mv k8s.py.new k8s.py &&
  sha256sum k8s.py > k8s.py.sha256 &&
  sha256sum -c k8s.py.sha256
python3 -B -m unittest discover -s tests -v
```

默认交付目录包含独立的 `k8s.py`、原始 Sealos 二进制归档、Kubernetes OCI 镜像 tar、`k8s-addons-amd64.tar.gz`、`linux-packages-amd64.tar.gz` 和五个同名 SHA256 文件。请直接交付目录内容，保持四个归档独立。大文件不进 Git。客户命令见 [README](README.md#使用官方包自选版本)。

<a id="jammy-media"></a>

## 从已发布的 Linux 分包补齐 Ubuntu 22.04 依赖

在联网备料机的本版源码根目录执行。输入为 v1.10.1 的 `linux-packages-amd64.tar.gz` 及同名 `.sha256`。以下步骤只生成新的 Linux 分包和它的校验文件，供[第 4 节](docs/DEPLOYMENT.md#p04)使用。输出目录须为新路径。部署机不需要 Git、构建工具、镜像站或联网 APT。

```bash
(
  set -eu
  SRC=/mnt/v1.10.1
  OUT=/mnt/jammy-media
  FILE=linux-packages-amd64.tar.gz
  (cd "$SRC" && sha256sum -c "$FILE.sha256" &&
    echo "f906531ece6daf211f295f527d04545ef62441f257b6c83d3ee97d398cb34798  $FILE" | sha256sum -c -)
  python3 -B scripts/build-kit.py --linux-from "$SRC/$FILE" --download -o "$OUT"
  (cd "$OUT" && sha256sum -c "$FILE.sha256" &&
    echo "377bb4d32c1f52a659f45374477e07866b3bd4591fa2d3224b93e258a845ee04  $FILE" | sha256sum -c -)
)
```

- 已有原始 DEB 缓存时，把 `--download` 替换为 `--debs /mnt/jammy-debs`。也可与 `--download` 同用，只下载缺项。支持 `--mirror https://镜像站/ubuntu`。路径和摘要固定在 [ubuntu-22.04-nfs.lock](scripts/ubuntu-22.04-nfs.lock)，更新时应先以 Ubuntu 发行密钥核验 Jammy 的 InRelease，再核对索引摘要及包名、版本、架构、原始 DEB 摘要。上游轮换后使用留存的同摘要原包。
- 新增的 19 个 DEB 包括 `xfsprogs`、`psmisc` 及配套库和工具。原包中的 `nfs-kernel-server` 与 `nfs-common` 同为 `1:2.6.1-1ubuntu1.2`，复用原始字节。新布局为 `deb/` 的 6 个基础包、`deb/nfs-server/` 的 20 个可选包、`rpm/` 的 17 个原包和 `SHA256SUMS`。原 `deb/nfs-check/` 布局和新版布局各自按内置清单严格验证。
- 保留三个原始归档和对应校验文件。将新版入口及其校验文件、新版 Linux 分包及其校验文件与这六个文件放在同一目录。无需修改历史发版校验清单，也不要把旧的同名分包混入交付目录。

## 从历史版本提取配套文件

客户自备官方 CLI 和 Kubernetes 镜像时，维护者可直接从已有的 v1.6.0 或 v1.7.0 完整包导出配套文件，也可用 v1.7.0 的 `sealos-addons-amd64.tar` 作为输入。以下旧包提取命令保留原系统包布局。Ubuntu 本机常驻 NFS 交付需同时加 `--debs /mnt/jammy-debs` 或 `--download` 补齐依赖。

```bash
python3 -B scripts/build-kit.py --addons-from /mnt/v1.7.0/sealos-kit-amd64.tar -o /mnt/components
(cd /mnt/components && sha256sum -c k8s-addons-amd64.tar.gz.sha256)
(cd /mnt/components && sha256sum -c linux-packages-amd64.tar.gz.sha256)
```

`scripts/addons.lock` 锁定 44 个路径和摘要。15 项进入组件 tar，24 个原始软件包由 `scripts/linux_packages.py` 导出。新版 Linux 分包还会加入 Jammy 锁定清单中的 19 项，合计 43 个软件包。另有 4 份旧版主机清单在私有工作目录按锁定内容还原，1 份安装辅助脚本由入口内嵌。构建和安装都核对受信来源。客户自选的 CLI 和集群镜像按各自独立摘要校验。更换组件或系统包需同步审核内置清单、架构、签名、依赖及兼容性。

`scripts/official.py` 在私有目录生成版本记录。Master 子进程和 Worker 临时入口根据同一个选择重算清单。指定四个归档时按内容检查角色，禁止用旧混合包替代组件包。旧版目录复用只提取清单内的配套文件。保留原有 `--archive` 与同版入口的校验规则。

## 制作离线交付包

在备料机从仓库根目录执行，使用 Python 3.9+。Git 源码不包含大镜像。需要已有的 [v1.0.0 原始制品](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.0.0) 或其解包目录。如果发布页只有版本说明，请使用保存的原始 tar.gz 或从首节点复用 `/opt/sealos-k8s-offline`。打包器验证固定的原始归档或内层清单和全部文件，仅复制清单内路径。

```bash
# 使用本地原包，联网下载并校验 K9s、26 个 Ubuntu DEB 和 17 个 Rocky RPM
python3 scripts/build-kit.py --release ./sealos-k8s-offline-amd64.tar.gz --download

# 备选方式，已有原始解包目录、K9s 官方归档、DEB 与 RPM 缓存，全程不联网
python3 scripts/build-kit.py --base-dir /opt/sealos-k8s-offline \
  --k9s-archive /mnt/offline/k9s_Linux_amd64.tar.gz \
  --nfs-deb /mnt/offline/nfs-kernel-server_2.6.1-1ubuntu1.2_amd64.deb \
  --debs /var/cache/apt/archives --rpms /mnt/offline/rocky-rpms -o /mnt/sealos-offline-amd64

# 仅需要脚本、文档和 K9s 时可生成增量包
python3 scripts/build-kit.py --overlay --download
```

默认输出为新目录 `sealos-offline-amd64/`。`-o` 只接受新目录，只有 `--overlay` 输出单个 tar。先在临时目录校验输入并组装，成功后再写入目标位置。每个归档都有同名 `.sha256`。分包构建需同时准备 Ubuntu 和 Rocky 两份缓存。可用 `--host-packages DIR` 及 `--extra-host-packages DIR` 从历史工作目录复用对应依赖，内容需与内置清单一致。

`--download` 仅用于备料机。使用 `--k9s-archive` 可直接提供本地 [K9s v0.60.0 Linux amd64 归档](https://github.com/derailed/k9s/releases/download/v0.60.0/k9s_Linux_amd64.tar.gz)。`scripts/k9s_tool.py` 固定归档和程序的 SHA256。Ubuntu 下载源支持 `--mirror https://镜像站/ubuntu`。`--debs` 按摘要匹配基础包、补充依赖和 NFS 服务包。也可用 `--nfs-deb` 指定同一份服务包。双节点临时 NFS 验收仍然只解包，不安装常驻服务。

`scripts/rocky-9.0-x86_64.lock` 固定了这次 Rocky 云镜像的 RPM 路径和摘要。该镜像报告 9.0，部分已装库来自 EL9.3。清单包含匹配这组库的 openldap-compat、sssd-nfs-idmap 和签名的 socat。可用 `--rocky-mirror` 指定保留相同目录结构的镜像站。建议保存完整缓存以免上游版本轮换。常规扩容要求 Worker 已信任发行版签名密钥。双机正式首装可在严格验证后修复缺失的 Rocky 9 正式公钥。预检使用 rpmkeys 和关闭所有仓库及插件的 DNF 测试事务，匹配的已装版本复用，不自动替换冲突版本。

## 专用集群的分步排障记录

通常使用 README 中的单条 `roundtrip`。以下仅供需要逐步核查的维护人员使用，不应在同一集群上重复执行两种流程。

### 移除 Worker 后重装 Master 并自动重新加入

仅用于计划重建的专用集群。先从 `remove-worker --plan` 核对 Worker UID、集群 UID 和 IP，确认所有节点上没有需要保留的数据。三步会删除旧集群和工作负载。不要把示例 UID 用于实际操作，不要在执行时自动取当前 UID 作为删除确认值。

```bash
set -eu
cd /opt/sealos-kit
master=192.168.7.10
worker=192.168.7.20
: "${WORKER_UID:?填入预演已核对的 Worker UID}"
: "${CLUSTER_UID:?填入已核对的 kube-system UID}"
python3 -B -u k8s.py remove-worker --master-ip "$master" --ip "$worker" \
  --expect-node-uid "$WORKER_UID" --prepare-rejoin </dev/null
python3 -B -u k8s.py reinstall --master-ip "$master" \
  --expect-cluster-uid "$CLUSTER_UID" </dev/null
python3 -B -u k8s.py add-worker --master-ip "$master" --ips "$worker" </dev/null
python3 -B -u k8s.py verify --master-ip "$master" --smoke --k9s-ui </dev/null
```

- 普通移除不生成额外凭据。计划重加时，在移除预演和执行中加 `--prepare-rejoin`。所有 Worker 均移除后才能重装。要求原 SSH 信任可用、OpenSSH 支持 restrict 和 expiry-time，且两机时间准确。
- 移除完成后为该 Worker 单独生成 Ed25519 临时密钥，私钥只存于 Master 的 root 专用目录 `/root/.ssh/sealos-rejoin-<IP>/`。授权仅允许首台 Master 来源，禁用转发和 PTY，按 Worker 本地时间两小时后失效。它仍是特权登录凭据，请保护好 Master。重装前自动实测登录，剩余不到 15 分钟则停止。重装照常删除原部署私钥并生成新密钥。
- `add-worker` 检验主机密钥、地址和 machine-id，独立登录成功才回收临时授权与同来源旧部署公钥。自动核对原 Master IP、固定选项、Ed25519 格式及 sealos-default 注释，重复或其他条目变化则停止。`--retire-key SHA256:完整指纹` 可重复，用于断言指定指纹在清单内。最终重新连接并核对保留的授权摘要和唯一部署指纹。不会替换 SSH 主机身份。
- 已准备重加时不支持 `add-worker --plan`。超时后用可信的 `--bootstrap-key` 和 `--host-fingerprint` 重新授权。若取消重加，请核实 job.json 中对应的临时公钥后撤销该行并清理专用临时目录。时间限制只自动失效授权，不会替代文件清理。
- 非 systemd-resolved 节点在首次启动前用临时 systemd 配置选择本地解析器。入群后移除临时配置，持久设置仅写入本机 kubelet。等待 containerd 和 CRI 都可用，再导入离线镜像。仅对 ctr/crictl 启动时的 ETXTBSY 有界重试。若仍冲突，导入线程会再次核对目标 machine-id 和制品摘要，并且仅重试一次该节点的镜像导入。其他错误仍保留扩容记录，禁止直接重复 add。
- 新节点 kubelet 在首次启动前等待本次离线镜像全部核验通过，避免系统 Pod 早于本地导入触发公网拉取。临时 systemd 配置将单次启动超时设为 180 秒，收尾时验证原文后撤销，不改已有节点。持续检查 API 时对短暂的 readyz 抖动限时等待。lvscare 静态 Pod 可能沿用旧日志序号，诊断时请比较运行起始时间和计数变化，保留历史日志。

## 开发和测试

### Ubuntu 22.04 和 Rocky 9.0 单机首装与常驻 NFS

- `fresh.SingleMaster` 仅允许本版分包中列出的系统指纹。装配阶段先验证原始 DEB、RPM 路径和摘要，再通过 `profiles.set_primary` 切换新工作目录的主依赖，最后生成 `manifest.json`。备用系统的依赖保留在 `host-profiles/`。原始归档、内置摘要、双机首装及重装的角色限制不变。
- 单机预检和正式首装均复用工作目录的入口。遇到 `NOKEY 350d275d` 时核对锁定的 Rocky 系统清单。预检在私有 RPM 库验签和模拟，正式安装才允许导入发行公钥并重做 DNF 测试。旧版完整目录和常规扩容保留原有验签要求。
- Ubuntu 本机存储在 `dependencies` 阶段用空源 APT 模拟基础包和存储包的联合事务。独立补装也先预演，实际安装复核 DEB 摘要、元数据和待变更清单。禁下载、删除和替换已装版本。普通客户端只允许补齐缺少的基础库。Worker、外部共享和未选配存储的流程均不安装常驻服务。
- `ubuntu_nfs.py` 在本机存储阶段为服务包安装临时设置仅针对 NFS 的 `policy-rc.d`，拒绝覆盖现有策略，结束时核对文件身份并撤销。先确认 2049 仍为空闲，再严格复查设备、挂载和工具。Jammy 使用 `/run/rpc_pipefs`，Rocky 使用 `/var/lib/nfs/rpc_pipefs`。两者共享同一个 `nfs_disk.py`、`nfs_rpc.py`、`nfs_server.py` 和 `storage_check.py`。
- `rpc_pipefs.target` 在手工卸载后仍可能为 active。校验真实挂载、文件系统类型和挂载单元，先准备 RPC 及 nfsdcld，再启动主服务。nfs-idmapd 绑定主服务，不能用它提前拉起未配置的 NFSD。复用服务时只补缺项。普通 `verify` 通过项目的磁盘保护文件识别本机常驻服务，只读检查。
- [Linux 5.14 客户端跟踪初始化](https://github.com/torvalds/linux/blob/v5.14/fs/nfsd/nfs4recover.c#L1896-L1947) 可能回退到 UMH。辅助进程恢复后还要确认内核创建了 `nfsd/cld`，且 systemd 报告的 nfsdcld 主进程打开了同一设备和 inode 的 FIFO。普通操作不重启运行中的主服务。`setup-nfs --restart-nfs-if-idle` 只为[空闲维护](docs/DEPLOYMENT.md#nfs-recovery)提供显式授权。预演不改服务，正式操作在持锁状态下再次核对身份、配置、卷、目录、客户端、挂载和连接。若管道已出现则跳过重启。
- `storage_check.test` 的临时存储类路径用于旧版专用共享验收。常驻路径省略 PVC 的 `storageClassName`，核对默认绑定、CSI 参数、容器内的实际 NFSv4.1 来源和权限，写入后等待本机卸载再只读重挂。仅清理与本次标记严格匹配的归档，保留常驻存储类及用户目录。
- 本地运行 `python3 -B -m unittest discover -s tests -p 'test_nfs*.py' -v` 和完整套件。实机先用 `setup-nfs --check-only`，再用 `--verify-rw` 和 `verify`。比较前后挂载 UUID、服务 InvocationID、存储类 UID 和资源版本、集群 UID、原有 PV/PVC。健康主机不注入故障，不重放首装。更新单文件后同步检查手册第 5 节的入口摘要，不改历史发布清单。

#### Ubuntu 22.04 单机验收基线

本次验证使用 Ubuntu 22.04.4 LTS amd64、5.15 通用内核、Python 3.10、独立 300 GiB 无签名空盘。按[相同的单机存储命令](docs/DEPLOYMENT.md#local-nfs)验证，留存以下结果供后续回归对照。

| 核对内容 | 实测结果 |
| --- | --- |
| 预检与安装 | 错误序列号被拒。带包预检 6/6，正式安装 9/9，四次公网 HTTPS 阻断探测生效，结束后移除临时规则 |
| 软件变更 | 本机已有磁盘工具。仅新增 6 个基础包和 1 个服务包，无升级或删除。另用 dpkg 状态副本离线模拟同时缺失 `xfsprogs`、`psmisc` 和 `libinih1` 的情况 |
| Kubernetes | v1.33.6 单节点 Ready，4 个 Chart 部署成功，14 个 Pod、20 个容器就绪，网络请求 6/6 |
| 存储 | XFS 按 UUID 挂载。默认 `nfs-client` 经 NFSv4.1 写入、卸载、只读重挂并核对归档，首装和 `setup-nfs --verify-rw` 复验均通过 |
| 独立复验 | 两个非 root Pod 在同一个 RWX 卷上完成 4 MiB 随机数据写入和回执，卸载后切换第三个 UID 只读重挂。宿主机、Pod 和归档的 SHA256 一致，清理后未遗留测试资源 |
| 重复执行 | 集群和节点 UID、文件系统 UUID、存储类 UID 与资源版本、6 个配置文件及 4 个 systemd 单元的 InvocationID 均不变 |

### 单机分包首装与扩容回归

仓库根目录的 `k8s.py.sha256` 只校验同目录的当前入口。历史发布清单保留当时的入口摘要，不随仓库入口的变化改写。交付说明见 [部署手册](docs/DEPLOYMENT.md#p04)。

- `cluster.cli` 在获取集群操作锁之前分派带 `--offline-dir` 的 `install` 和 `check`。外层任务复用 `roundtrip.launch` 的任务锁和报告机制。工作目录内的入口执行普通 `check`、`install`、`verify --k9s-ui`，不再传入 `--offline-dir`，避免递归和锁重入。
- `fresh.Installer` 共用介质装配、版本和 Chart 检查、首台控制面安装与身份复核。`SingleMaster` 不请求 Worker 凭据，不下载、不走删除路径。预检用临时目录，正式安装保留 `sealos-kit/official.lock`、入口、两套系统依赖和镜像。入口只从内嵌资源组装，输入目录中的其他 Python 文件不参与执行。
- 运行 `python3 -B -m unittest discover -s tests -p test_single_master.py -v`。测试使用小型模拟归档和主机替身，覆盖单机 6 阶段预检与 8 阶段首装、错误归档、身份漂移、回收隔离、K9s 验收以及扩容传输文件选择。再运行 `python3 -B -m unittest discover -s tests -p test_ubuntu_nfs.py -v` 检查 Jammy 离线包、服务启动保护和旧版兼容。带存储单机正式报告应为 9/9。再运行完整套件检查双机 15 阶段和旧版完整包路径。
- 实机回归时，从空白 Ubuntu 22.04 x86_64 Master 及已校验的四个分包开始。按[单机首装](docs/DEPLOYMENT.md#p06)核对总结果、6/6 网络请求、K9s 节点和 Pod、工作目录及临时网络规则恢复。再按[扩容步骤](docs/DEPLOYMENT.md#p14)预演并增加 Rocky Worker、两台 Ubuntu Master。检查加入前后 `kube-system` UID 和原 Master Node UID 未变、新增角色、etcd 投票成员及端点、节点 Ready 与网络测试。此回归不需要重建原集群。

### 单文件清理和原地扩容

独立复验走 `verify --test-nfs --worker-ip …` 的 `StorageVerification`。要在没有源码的目录中实际调用生成的 `k8s.py`，覆盖参数解析后的延迟导入。仅执行 `--help` 无法验证该路径。临时 writer 和 reader 分别完成实际 I/O，以调度节点、终态、容器退出码、重启次数和日志中的随机值核对结果。检查报告中两次摘要相同，且卷、导出目录、挂载及 2049 监听均已回收。

- `scripts/lifecycle.py` 由 `singlefile.py` 内嵌。`SplitReset` 从受校验的四包临时组装工具，调用原 reset 预演与受 UID 保护的清理。`Rehearsal` 先冻结分包并核对双机，再复用清理、空机检查、单机首装和 `Expansion`。子任务使用独立状态文件，在父任务锁内复测同一组临时出口规则。失败时父任务统一撤销规则。
- `Expansion` 先核对原 UID、工作目录、存储范围和授权，再做隔离、预演和一次正式加入。用 `--basic` 调用原加入逻辑以免递归。三份 JSON 的 `proof` 应一致，节点表应增加指定目标。`continuity.jsonl` 每次 API 采样均保存原集群与控制面身份。完整验收还检查跨节点 NFS 随机标记及回收、Ingress 连续探测和近期事件。报告按白名单归档并校验。
- `reset_network.cleanup_proxy` 只重试已知 KUBE 集合内核暂时占用。每次重试前再核对 IPVS，其他错误、原生集群表、新出现的服务和超限均失败。Worker 的 nft 0.9.8 兼容分支保留原有退出条件。清理后仍须验证网络残留。
- 分别运行 `python3 -B -m unittest discover -s tests -p test_lifecycle.py` 和完整套件。实机按[专用双机测试](docs/DEPLOYMENT.md#p23)，核对四份子报告、双机隔离解除、三份身份记录和单机后续维护路径。不要提交日志、主机身份、验收包或密钥。

### 分包下载与重建回归

`scripts/singlefile.py` 将已有的 `releases/v*/SHA256SUMS` 编入入口。发布新版本时先固定四个数据包的可信摘要，再生成入口，避免将入口自己的最终摘要作为本次构建输入。原始 Release 不随修复回写。未内置的分包版本可通过 `--release-checksums` 读取可信的本地清单。不要从提供数据的临时 Worker 动态获取信任根。

`scripts/split_release.py` 复用单文件的 `download --asset`。通过 SSH 临时下发的也是当前入口。验证两端文件摘要、路径、类型及长度，结束时删除本次 Worker 暂存目录。`scripts/fresh.py` 的 `Rebuild` 仅从显式分包 `roundtrip` 入口调用，先准备介质和完成双机检查，再预演移除、隔离、移除和重置。正常 `fresh` 不调用任何删除入口。不要将备料时间混入 15 个首装阶段。

回归测试见 `tests/test_split_rebuild.py`。实机使用[分包重建命令](README.md#分包重建双节点集群)，选择只有 Worker 能访问 GitHub 的专用测试环境，不强制指定下载节点。核对以下结果。

- 旧 UID、指纹、受管主机或清单不匹配时必须在移除前退出。安装前的 Sealos 版本子进程使用私有 HOME，不创建真实的 `~/.sealos/logs`。不要在预检中删除用户的同名目录。
- 核对 `download.log`、`before-hosts.log`、`before-worker.log` 和报告，确认内网回传、四个 SHA256、清理前依赖检查和隔离状态。模拟新部署密钥认证失败，确认保留临时授权。正常流程中先切换 SSH 再回收授权，重加预演时不能依赖临时密钥。
- 检查报告总结果与所有阶段退出码，确认新旧集群和节点 UID 不同，CA 已轮换，其他 SSH 授权未被改变。核对 K9s 两个视图、NFS 跨节点读写及回收，检查两端公网限制和临时目录均已撤销。

### 首装与兼容性

`scripts/fresh.py` 编排新机两节点首装，`scripts/rocky.py` 负责受限的发行版密钥修复。两者由 `scripts/singlefile.py` 内嵌。`fresh` 复用 `roundtrip.py` 的报告、互斥锁、临时网络规则和验收方法，使用独立的阶段表，不复用删除重装流程。正式首装的系统信任变更仅发生在签名、RPM 清单副本和依赖预演全部通过后。限制在匹配的 Rocky 9.0 x86_64 配置，要求 GnuPG 和 SQLite RPM 数据库。`--check-only`、普通 `check` 及扩容预演均不会导入公钥。

发布验证先核对手动指定四个归档与自动扫描目录产生相同的工作清单。将镜像与组件互换、混放或删除 DEB/RPM、篡改清单都应在安装前失败。实际主机先测 `fresh --check-only`，再正式执行 `fresh`。检查 `state.json` 总结果、15 项退出码、两端隔离复测、K9s 节点与 Pod 视图、跨机 RWX 读写回收、Ingress 连续探测及临时目录清理。故障测试应覆盖错误指纹、错误摘要、损坏签名、第二台机器开启隔离失败及加入失败，不得自动重复变更。

[Bash 预检与分步安装脚本](scripts/check-single-node-host.sh) 随入口内嵌，原始 v1.0.0 输入仍需匹配原摘要。`scripts/build-kit.py` 负责备料，`scripts/cluster.py` 负责首节点和扩容，`scripts/offline.py` 负责离线制品与节点操作。使用 `python3 -B -m unittest discover -s tests -v` 运行标准库测试。模拟测试覆盖两种角色的命令、顺序、身份和失败保护。上线前仍需在独立空白主机上验证断网安装、真实加节点和故障恢复。

## 更换 Sealos 或 Kubernetes

客户可直接替换相应的官方归档和同名摘要，不必构建。保留 Sealos 官方文件名，集群镜像由 OCI 内容识别。维护者如需随默认交付目录附送其他 Sealos CLI，可向 `scripts/build-kit.py` 同时传入 `--sealos-archive` 和 `--sealos-sha256`。更换版本后应重新验证两台主机、镜像、Chart 和实际运行情况。分包首装仅用于新机，不会升级已有集群。
