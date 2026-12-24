# sealos-k8s-addon

在一台空白 Linux 主机上离线建立可扩容的 Kubernetes 集群。首台主机同时运行控制面和工作负载。初始化明确传入 `sealos run … --masters <私网 IP>`，不使用 `--single`。后续从首台 Master 执行 `sealos add`。

## 已有完整离线包

将 `sealos-kit-amd64.tar` 及对应的 `.sha256` 文件复制到首台主机。核对校验值来自可信的交付渠道。以下示例使用 root 登录，所有 IP 都要替换为真实私网地址。

```bash
sha256sum -c sealos-kit-amd64.tar.sha256 &&
  tar -xf sealos-kit-amd64.tar -C /opt &&
  cd /opt/sealos-kit &&
  python3 scripts/cluster.py install --master-ip 192.168.7.10
```

请使用空目录解包。`install` 自动执行预检。若只想查看检查结果，先在解包目录执行 `python3 scripts/cluster.py check --master-ip 192.168.7.10`。检查命令不安装软件、不初始化集群。已有集群请使用 `verify`，不要执行 `install`。

### 适用范围

- 默认系统依赖对应 Ubuntu Server 22.04、x86_64 云主机。使用 systemd、Python 3.9+ 标准库、Bash、OpenSSH 服务端和客户端、OpenSSL、curl、tar、iproute2、iptables、kmod、procps 和系统包管理器。要求 root 私钥登录 TCP 22，首台主机允许经私网 IP 连接自身。脚本不修改 sshd 策略。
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
| Sealos / Kubernetes / Helm | 5.1.1 / v1.33.6 / v3.21.0 |
| [K9s](https://github.com/derailed/k9s/releases/tag/v0.60.0) | v0.60.0，首台 Master 的终端管理工具，安装到 `/usr/local/bin/k9s` |
| Cilium | 1.19.4，Kubernetes IPAM，VXLAN，保留 kube-proxy |
| ingress-nginx | Chart 4.15.1，hostNetwork 80/443，NodePort 30080/30443 |
| metrics-server | Chart 3.13.1，保留 kubelet TLS 验证 |
| CSI Driver NFS | Chart 4.13.6，只安装驱动及客户端。自行提供 NFS Server、共享目录及 StorageClass |

## 一键清理和离线重装

**两个操作都会删除整个集群、工作负载、证书和 etcd 数据。重装后旧 kubeconfig 失效。** 适用于本项目部署的 Ubuntu 22.04 amd64 专用单 Master 主机，要求 API、SSH 自连接、Cilium 和 kube-proxy 在清理前可用。已有多个节点时拒绝执行。请事先备份需要保留的数据。

在首台 Master 的完整解压目录操作，使用 root。先预演，核对目标 IP、kube-system UID、存储数量和拟卸载的依赖。预演会临时复制并验证卸载工具，不删除集群。将示例 IP 和 UID 替换为此次确认的值。以下两条执行命令**二选一**。

```bash
cd /opt/sealos-kit
python3 scripts/cluster.py reset --master-ip 192.168.7.10 --plan
```

只清理，完成后保留离线包，主机可直接重新执行 install。

```bash
python3 scripts/cluster.py reset --master-ip 192.168.7.10 --expect-cluster-uid 11111111-2222-3333-4444-555555555555
```

从正在运行的旧集群直接重装。预演可用 `reinstall --master-ip 192.168.7.10 --plan`。新集群验收成功后会显示新旧 UID。

```bash
python3 scripts/cluster.py reinstall --master-ip 192.168.7.10 --expect-cluster-uid 11111111-2222-3333-4444-555555555555
```

- 执行时必须传已核对的原始 UID。不要在命令中动态读取当前 UID，否则误重放命令可能删除新集群。存在 PV 或 PVC 时默认停止。仅在核对外部存储、备份和回收策略并接受数据丢失后，才可额外传 `--allow-storage-loss`。脚本不会擦除外部 NFS 服务端。存在活动 NFS 挂载时仍需先安全卸载。
- 使用当前完整包内的镜像、Chart、系统依赖和 K9s。只拿到旧版 v1.1.1 包时没有这两个新入口。可用下文打包器制作新完整包，或将本版本增量包校验后解压，复用已有的同版原始制品目录。保留活动交付目录及原始归档，避免把制品放到待清理路径中。
- 清理前检查集群身份、节点数、离线摘要、容器数据、IPVS、挂载、网络命名空间及 APT 模拟结果。暂存并核验已固定版本的 kube-proxy、Cilium 和 ipset 工具。检测到其他运行时、非集群服务或未知数据时停止，需人工核实归属。
- 原始 reset-k8s 确认 Sealos 已完成卸载后，自动处理已知残留。清理 CNI、BPF、IPVS、集群专用规则、容器和日志目录、Kubernetes 配置、Sealos 状态、包内 CLI、部署专用 SSH 记录。保留登录凭据和 K9s 用户设置。仅恢复本流程明确管理的主机项，不重装操作系统。
- 新安装在 `/var/lib/sealos-k8s-setup/host-before.json` 记录原有依赖、工具和转发及临时端口范围。旧版无记录时根据 APT 历史和本地包版本判断 6 项依赖的归属，没有依据则保留。旧版默认按专用主机处理同版工具和部署密钥，恢复 IPv4 转发关闭以及临时端口范围 32768–60999。
- 只有清理验收成功才进入正常的离线 install。若卸载后仍留有 `/var/lib/sealos-k8s-reset/pending.json`，排除报错后以相同 IP 和原 UID 重试原命令，脚本只继续清理已确认卸载的集群，禁止重复调用 Sealos reset。若已进入新集群安装且留下 bootstrap.pending.json，请按下文使用 resume。不要删除锁文件或跳过身份检查。

## 在已有集群上单独安装或升级 K9s

新建集群时 `install` 和 `resume` 会自动安装 K9s。它只在首台 Master 上运行，不创建 Kubernetes 工作负载、Service 或 RBAC，也不会随扩容分发至新节点。

已有本项目部署的集群可以使用新版增量包。将增量包及其校验文件放在首台 Master 的同一目录，执行以下命令。将示例地址改成首台 Master 的私网 IP。这个独立入口会核对本机、Sealos 清单和集群 UID，无需原始镜像目录。它不会重启服务或重装 Kubernetes 和 Helm 插件。

```bash
sha256sum -c sealos-overlay-amd64.tar.sha256 &&
  workdir=$(mktemp -d /opt/sealos-tools.XXXXXXXX) &&
  tar -xf sealos-overlay-amd64.tar -C "$workdir" &&
  cd "$workdir/sealos-kit" &&
  python3 scripts/cluster.py install-k9s --master-ip 192.168.7.10
```

已安装同一版本且摘要一致时会复用文件。不同版本默认停止，确认需要替换后在上述目录执行 `python3 scripts/cluster.py install-k9s --master-ip 192.168.7.10 --replace`。脚本会先核验新程序的 SHA-256 和版本，保留旧程序为 `/usr/local/bin/k9s.bak-<摘要前16位>`，再原子替换。符号链接或其他安装路径需要先核实来源。不会改写用户的 K9s 配置。

```bash
k9s version --short
k9s --kubeconfig /etc/kubernetes/admin.conf --readonly -c nodes
```

使用 `:pods` 查看 Pod，`:nodes` 查看节点，`:q` 退出。`--readonly` 用于限制本次界面的写操作。示例使用管理员凭据，给其他用户使用时请提供符合其权限的 kubeconfig。

## 扩容现有集群

只在原始 Master 上运行。保留 `/root/.sealos/default/Clusterfile`、`/var/lib/sealos`、`/var/lib/sealos-k8s-setup`、部署密钥、`/etc/kubernetes/admin.conf` 和完整离线包。已有旧流程建立的集群须具备匹配的 cluster.uid、正常的四个组件及已启用的 kubelet 服务端证书引导。

### 新节点准备

- 每台新主机使用唯一的主机名、machine-id 和私网 IP。确认节点间 TCP 22、6443、10250、镜像仓库 TCP 5000、Cilium VXLAN UDP 8472 等所需通信。Master 间还需 etcd TCP 2379/2380。按实际拓扑检查防火墙、Cilium 健康检查和验收流量，仅对受信内网开放所需端口。
- 将首台 Master 的 `/root/.ssh/id_sealos-install.pub` **公钥**经可信渠道配置到新节点 root 的 authorized_keys，建议限制源地址为首台 Master。保留原有登录方式。用云控制台核验新主机 Ed25519 公钥，将核验过的 `IP ssh-ed25519 公钥内容` 添加到首台 Master 的 `/root/.ssh/known_hosts`。不要把私钥或 admin.conf 手工分发给新节点。
- 增加 Master 前确认 etcd 健康并按现有流程备份。单控制面存在单点故障，通常从 1 台扩到 3 台。增加 Worker 只增加工作负载容量。生产高可用还需验证 API 入口、镜像仓库和节点故障切换。

### 执行命令

在首台 Master 的 `/opt/sealos-kit` 下运行。`--ips` 后接一个或多个以空格分隔的地址。`--plan` 会向每个新节点临时传输约 1.1 GiB 离线制品，执行主机检测和依赖模拟，随后清理暂存目录，不安装软件或执行加节点命令。

```bash
cd /opt/sealos-kit
FIRST=192.168.7.10

# 预演增加 Worker
python3 scripts/cluster.py add-worker --master-ip "$FIRST" --ips 192.168.7.20 --plan

# 确认预演成功后增加 Worker
python3 scripts/cluster.py add-worker --master-ip "$FIRST" --ips 192.168.7.20

# 增加两台 Master
python3 scripts/cluster.py add-master --master-ip "$FIRST" --ips 192.168.7.11 192.168.7.12
```

脚本检查集群 UID、Sealos 版本和本地镜像、现有节点角色、etcd 健康、全部目标地址及机器身份。所有目标通过预检后才准备主机。Worker 使用 `--nodes`，Master 使用 `--masters`。加入时监测远端 containerd，导入插件镜像并核对 12 个引用，避免依赖公网拉取。加入后检查角色、kubelet TLS、DaemonSet、Metrics 及 etcd 投票成员，在新节点启动临时客户端，访问首台 Master 上的测试 Pod 和 Service。扩容不调用初装或单节点插件安装流程。

### 验收和故障恢复

```bash
# 只读检查
python3 scripts/cluster.py verify --master-ip 192.168.7.10

# 额外按节点验证 Pod、Service DNS、Ingress 80 和 NodePort 30080
python3 scripts/cluster.py verify --master-ip 192.168.7.10 --smoke
```

`verify` 报告首台 Master 上的 K9s 安装状态，旧集群未安装 K9s 时仍能继续验收。它检查 API、主机身份、全部节点 Ready、kubelet 服务端证书、控制面静态 Pod、etcd 成员和端点、Helm 版本、关键工作负载、CSI 注册、首台 Master 的插件镜像和每台节点的实时指标。`--smoke` 使用已有镜像和 `imagePullPolicy: Never`，要求返回 HTTP 200 及本轮随机标记。测试会创建并清理独立的 `sealos-test-*` 命名空间。若被强制中断，核对输出中的命名空间再清理。测试不涉及持久卷读写或真实业务流量。

| 场景 | 处理方式 |
| --- | --- |
| 预检、依赖或 SSH 准备失败 | 修复报错，确认主机仍为空白，再执行原命令 |
| 首节点安装中断且存在 bootstrap.pending.json | 排查日志后执行 `python3 scripts/cluster.py resume --master-ip 192.168.7.10`。已有 install.pending 时原脚本只继续确认控制面，已有 cluster.uid 时跳过初始化。续装可再次执行 Helm upgrade |
| 扩容中断且存在 add.pending.json | 先核查 Clusterfile、`kubectl get nodes -o wide`、`kubectl get csr` 和 etcd。确认所有目标已正确加入且保留暂存目录后，运行 `python3 scripts/cluster.py finish-add --master-ip 192.168.7.10` 重试镜像导入、证书处理和验收 |
| 只有部分目标加入，或 Sealos 与 Kubernetes 清单不一致 | 停止自动化，保留状态和日志，按实际成员状态处理。脚本不会自动 reset、回滚 etcd 或重复执行 add |

## 制作离线交付包

在备料机从仓库根目录执行，使用 Python 3.9+。Git 源码不包含大镜像。需要已有的 [v1.0.0 原始制品](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.0.0) 或其解包目录。如果发布页只有版本说明，请使用保存的原始 tar.gz 或从首节点复用 `/opt/sealos-k8s-offline`。打包器验证固定的原始归档或内层清单和全部文件，仅复制清单内路径。

```bash
# 使用本地原包，联网下载并校验 K9s 和 Ubuntu 22.04 的 6 个系统依赖
python3 scripts/build-kit.py --release ./sealos-k8s-offline-amd64.tar.gz --download

# 备选方式，已有原始解包目录、K9s 官方归档与六个 DEB 缓存，全程不联网
python3 scripts/build-kit.py --base-dir /opt/sealos-k8s-offline \
  --k9s-archive /mnt/offline/k9s_Linux_amd64.tar.gz \
  --debs /var/cache/apt/archives -o sealos-rebuilt.tar

# 已经保有 v1.0.0 原目录的主机可以只接收增量包
python3 scripts/build-kit.py --overlay --download
```

`--download` 仅用于备料机，下载固定摘要的 [K9s v0.60.0 Linux amd64 归档](https://github.com/derailed/k9s/releases/download/v0.60.0/k9s_Linux_amd64.tar.gz) 和 Ubuntu 依赖。使用 `--k9s-archive` 可直接提供本地 K9s 原包。归档保存在 `tools/k9s_Linux_amd64.tar.gz`，由 `scripts/k9s_tool.py` 固定归档和程序的 SHA-256。Ubuntu 下载源支持 `--mirror https://镜像站/ubuntu`。目标机不需要运行打包器。`--debs` 根据摘要匹配已有的六个包，不会将缓存里的其他包带入交付物。需要额外传递依赖时，使用 `--host-packages DIR` 指定自行准备和验证过的完整系统依赖集，替换默认依赖。DIR 包含三行的 `HOST-OS.txt`（ID、VERSION_ID、uname -m）、`packages/*.deb` 或 `packages/*.rpm` 及覆盖这些文件的相对路径 `SHA256SUMS`。其他发行版要独立验证内核、包管理器和依赖，不能直接混用 Ubuntu 软件包。

完整包默认输出 `sealos-kit-amd64.tar` 及 `.sha256`。增量包包含运行脚本、README、K9s 官方归档和系统依赖，在已有原包的主机上这样接入。确保 `/opt/sealos-kit` 尚不存在。

```bash
test ! -e /opt/sealos-kit &&
  sha256sum -c sealos-overlay-amd64.tar.sha256 &&
  tar -xf sealos-overlay-amd64.tar -C /opt &&
  ln -s /opt/sealos-k8s-offline /opt/sealos-kit/sealos-k8s-offline &&
  cd /opt/sealos-kit &&
  python3 scripts/cluster.py verify --master-ip 192.168.7.10
```

## 开发和测试

原始 [Bash 预检与分步安装脚本](scripts/check-single-node-host.sh) 和 v1.0.0 摘要保持兼容。`scripts/build-kit.py` 负责备料，`scripts/cluster.py` 负责首节点和扩容，`scripts/offline.py` 负责离线制品与节点操作。使用 `python3 -B -m unittest discover -s tests -v` 运行标准库测试。模拟测试覆盖两种角色的命令、顺序、身份和失败保护。上线前仍需在独立空白主机上验证断网安装、真实加节点和故障恢复。
