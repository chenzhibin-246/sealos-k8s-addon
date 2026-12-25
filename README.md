# sealos-k8s-addon

在一台空白 Linux 主机上离线建立可扩容的 Kubernetes 集群。首台主机同时运行控制面和工作负载。初始化明确传入 `sealos run … --masters <私网 IP>`，不使用 `--single`。后续在首台 Master 通过 `add-worker`、`add-master` 离线扩容，用 `remove-worker` 移除空闲工作节点。

## 已有完整离线包

将 `sealos-kit-amd64.tar` 及对应的 `.sha256` 文件复制到首台主机。核对校验值来自可信的交付渠道。以下示例使用 root 登录，所有 IP 都要替换为真实私网地址。

```bash
sha256sum -c sealos-kit-amd64.tar.sha256 &&
  tar -xf sealos-kit-amd64.tar -C /opt &&
  cd /opt/sealos-kit &&
  python3 scripts/cluster.py install --master-ip 192.168.7.10
```

请使用空目录解包。`install` 自动执行预检。若只想查看检查结果，先在解包目录执行 `python3 scripts/cluster.py check --master-ip 192.168.7.10`。检查命令不安装软件、不初始化集群。已有集群请使用 `verify`，不要执行 `install`。

### 从 GitHub Release 断点续传

在可联网的备料机使用仓库中的 `scripts/fetch-kit.py`。从可信渠道核实版本和附件 SHA256 后，在空目录运行。默认下载完整包，`--overlay` 选择增量包。示例是历史制品的下载校验，新功能需使用包含本次修改的构建。

```bash
python3 /path/to/scripts/fetch-kit.py --version v1.3.0 --jobs 8 \
  --sha256 d5dbc800547312de001e0b1a0325b928f22d19a8ac6c2ae9da3882b772af82fc
```

下载器优先使用 GitHub Release 直链，连接超时或 HTTP 错误时在直链和官方 API 间有限重试。API 路径核对版本、发布状态、附件来源和可用的摘要。所有路径检查发布校验文件、HTTPS 分段范围和合并后的完整摘要。校验冲突直接停止。单独使用下载器时，网络中断后在原目录重跑相同命令可续传。保留两倍归档大小的空间。目标主机离线安装不调用下载器。

## 一条命令重装并验收双节点测试集群

**此操作会删除原集群、etcd 数据和旧部署密钥。** 只用于本项目管理的专用测试环境。首台 Ubuntu 22.04 Master 和一个 Worker 均须 Ready，主机之间的 SSH 信任及部署密钥须有效。支持 Rocky Linux 9.0 Worker。发现额外命名空间、业务工作负载、PV、PVC、StorageClass 或未完成的操作会中止。检查仅覆盖脚本识别的资源，运行前请确认没有需要保留的数据，操作期间不要并发变更集群。

在 Master 上使用包含 `scripts/roundtrip.py` 的本仓库检出目录。入口脚本从 GitHub Release 下载并运行指定版本完整包中的 `cluster.py`。下面选用已发布的 [v1.3.1](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.3.1)，该版本自身没有外层入口。准备至少 5 GiB 空闲工作空间，另留足重装时的镜像空间。使用 root，脚本和任务目录应位于集群清理范围之外。

先用 `kubectl get ns kube-system -o jsonpath='{.metadata.uid}'` 和 `kubectl get nodes -o custom-columns='NAME:.metadata.name,IP:.status.addresses[0].address,UID:.metadata.uid'` 核对目标。下例中的两个私网 IP 和两个 UID 必须替换为本次确认的值。不要在自动重试中动态读取新 UID 作为销毁许可。

```bash
python3 -B -u scripts/roundtrip.py \
  --master-ip 192.168.7.10 --worker-ip 192.168.7.20 \
  --expect-cluster-uid 11000000-0000-0000-0000-000000000000 \
  --expect-node-uid 22000000-0000-0000-0000-000000000000 \
  --version v1.3.1 --sha256 83c345385d78cafafbecd01280eb8394b7e334db265f3322a49b5e6c77e528b7 \
  --jobs 8 --isolate --test-nfs
```

如需断开 SSH 后继续，在同一条命令的 `python3` 前加上 `systemd-run --working-directory="$PWD" -p StandardInput=null -p Restart=no`。用 `journalctl -u <输出的单元名> -f` 查看进度。后台提交成功只表示已启动，以任务目录中 `state.json` 的最终结果为准。

1. 再次核验 kube-system UID、Worker UID、节点身份和工作负载。下载完整包，核对指定 SHA256、发布校验文件、归档路径、系统依赖、K9s 和离线镜像清单。下载阶段需要联网。身份或摘要不一致会在移除节点前退出。
2. 检查两端系统依赖和存储验收条件，执行移除预演。可选的 `--isolate` 使用各自的临时 nftables 表限制两端默认网卡新建的公网连接。保留管理连接、私网、Pod 网络和必要的时钟、地址配置流量。要求单一 IPv4 默认出口、无 IPv6 默认路由、systemd 和 nft。加入前后检查拦截计数，结束时删除本轮规则，另有 45 分钟自动过期定时器。此选项不隔离内网代理服务。
3. 依次执行 `remove-worker --prepare-rejoin`、`reinstall`、`add-worker`。核验原控制面、限时重加授权、新集群 UID、新 CA、节点身份变更、部署密钥轮换和其他 SSH 授权保持不变。安装及扩容阶段仅使用已校验的包和集群内网。
4. 运行 `verify --smoke --k9s-ui`，核对真实 K9s 节点及 Pod 界面、Pod IP、DNS、Ingress 和 NodePort。检查 etcd、API、证书、运行时、Sealos 仓库鉴权、Helm、Cilium/Hubble、CSI 注册、Metrics Server 和 Pod 指标覆盖。
5. 组件检查成功后才执行 NFS 动态供给。Master 写随机标记，删除写入 Pod，Worker 重新挂载并读回。检查回收、最终节点健康、事件、包内文件完整性及清理结果。NFS 直接依赖当前进程已完成的阶段，无需等待整个任务退出。

### NFS 验收方式

- `--test-nfs` 在备料阶段通过 APT 下载锁定的 Ubuntu Jammy amd64 `nfs-kernel-server=1:2.6.1-1ubuntu1.2` 并检查 SHA256。也可加 `--nfs-deb /绝对路径/包.deb` 指定相同文件。只解包使用，不安装常驻服务。Master 须支持 nfsd、mount/net 命名空间及 socat，Worker 的 SSH 服务须允许仅回环地址的反向端口转发，两端均需空闲的 TCP 2049 且无现有 NFS 挂载。临时服务通过回环和 SSH 隧道进行跨节点 CSI 验收，结束后检查导出目录、监听和挂载。此模式不验证外部存储设备。
- 要测试真实后端，请将 `--test-nfs` 替换为 `--nfs-server 192.168.7.30 --nfs-share /dedicated-test`。使用两端都能访问并允许动态创建和删除子目录的专用 NFSv4.1 共享。

### 查看结果及处理失败

入口打印本轮绝对目录，默认为 `/opt/sealos-release/run-<随机值>`。也可用 `--run-dir` 指定仅 root 可写的父目录下全新绝对路径。每次运行独占执行锁，标准输入关闭。任务目录保留完整包、解包后的 `sealos-kit/`、文件清单 `manifest.json`、分阶段日志，以及每个阶段原子更新的 `state.json` 和 `report.md`。日志和报告包含内部地址等环境信息，请限制访问。

只有所有阶段和清理都通过才返回 0 并报告 `PASS`。普通异常会写入失败阶段和退出码，跳过后续业务步骤并尝试清理临时设施。异常断电、强制杀进程等情况可能留下 `RUNNING`。这时请先核实主机、日志、限时凭据和集群实际状态。重装没有自动回滚，脚本不会复用旧任务目录、自动放宽存储检查或重放已执行的销毁步骤。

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

### 混合系统和首次 SSH 授权

使用含两套依赖的完整包。脚本逐台核对目标机 `ID`、`VERSION_ID` 和架构，再传输对应目录及固定摘要的镜像。Ubuntu 22.04 使用 DEB，Rocky 9.0 使用 RPM。版本或架构无对应包时停止。已建立 SSH 信任的节点直接执行下一节命令。

如果新主机还没有部署公钥，可在首次加入时提供 Master 本机已有的初始登录密钥路径和经云控制台独立核对的主机指纹。下例中指纹须替换为在新机控制台执行 `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` 得到的完整 SHA256 指纹。初始密钥必须属于 root 且其他用户无访问权限。这两个参数只用于单台新机，不能与 `--plan` 同用。

```bash
python3 scripts/cluster.py add-worker --master-ip 192.168.7.10 --ips 192.168.7.20 \
  --bootstrap-key /root/.ssh/cloud-login --host-fingerprint 'SHA256:替换为核实过的指纹'
```

核验通过后记录主机身份，仅在现有授权文件中追加限首台 Master 来源的部署公钥。保留原有 SSH 登录方式。首次授权完成后，即使后续预检失败，信任和公钥也保留供重试使用。新 Worker 加入后脚本会核对 Sealos 自动写入的 `/root/.kube/config`，仅清除与本集群管理员文件摘要完全相同的副本。未知配置会阻止操作。失败中断时也应检查目标机是否留下该文件。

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

脚本检查集群 UID、Sealos 版本和本地镜像、现有节点角色、etcd 健康、全部目标地址及机器身份。所有目标通过预检后才准备主机。Worker 使用 `--nodes`，Master 使用 `--masters`。加入时监测远端 containerd，导入插件镜像并核对 12 个引用，避免依赖公网拉取。加入后检查角色、kubelet TLS、DaemonSet、Metrics 及 etcd 投票成员，在首台 Master 与新节点之间双向调度临时工作负载，验证 Pod、Service DNS、Ingress 和 NodePort 的 HTTP 及 HTTPS 路径。扩容不调用初装或单节点插件安装流程。

新节点按本机可用的非回环解析器选择 `/run/systemd/resolve/resolv.conf` 或 `/etc/resolv.conf`。需要变更时先备份到 `/var/lib/kubelet/config.before-sealos-<摘要>.yaml`，只重启新节点 kubelet。不会把 Rocky 的路径写回集群 ConfigMap。升级 kubeadm 后请复核本地路径。Worker 自动设置 `node-role.kubernetes.io/worker` 标签。

### 移除一个空闲 Worker

仅支持本项目的专用节点、运行中的 Sealos 5.1.1 和配套 Cilium、kube-proxy IPVS、lvscare。操作会卸载该节点的 Kubernetes 和 containerd，清理节点运行时数据、CNI、BPF 和集群网络。保留 SSH 授权、系统依赖和基础转发配置，便于用原来的 `add-worker` 命令再次加入。不会删除云主机或清除 Master。先迁出业务并确认数据安全。

```bash
python3 scripts/cluster.py remove-worker --master-ip 192.168.7.10 --ip 192.168.7.20 --plan

# 将示例 UID 替换为预演显示、已核对的目标 Node UID
python3 scripts/cluster.py remove-worker --master-ip 192.168.7.10 --ip 192.168.7.20 \
  --expect-node-uid 11111111-1111-1111-1111-111111111111

# 需要重新加入时执行
python3 scripts/cluster.py add-worker --master-ip 192.168.7.10 --ips 192.168.7.20
```

- 预演只暂存校验工具并检查身份和范围，不封锁节点。确认参数用 **Node UID**，节点重加后会变化。旧命令不能重放。
- 脚本检查 Kubernetes 和 Sealos 清单、CA、机器身份、etcd、挂载和网络范围。目标只能有配套的四个 DaemonSet 和 lvscare 静态 Pod。遇到业务 Pod、目标卷挂载、集群本地 PV、NFS 挂载、其他运行时或无法确认的网络状态会停止。脚本不强制驱逐或删除用户数据卷。
- 先 cordon、drain 并再次核对，随后仅调用 `sealos delete --nodes`。确认两侧清单已一致移除目标后才清理残留并验收剩余节点。Rocky 旧版 nft 的兼容处理仅限 IPVS 已清空、没有原生 kube-proxy 表且报错符合已知版本问题的情况，收尾仍检查规则、接口和 BPF。
- 若保留 `/var/lib/sealos-k8s-setup/remove.pending.json`，先检查节点、Clusterfile 和日志。两侧都已移除时用原命令继续收尾，不重复调用删除。若删除尚未开始、成员与工作负载均未变，在原命令末尾增加 `--cancel` 核验并恢复调度。若只完成部分步骤，保留现场，切勿手工删除任务记录或使用全局 reset。

### 移除 Worker 后重装 Master 并自动重新加入

仅用于计划重建的专用集群。先从 `remove-worker --plan` 核对 Worker UID、集群 UID 和 IP，确认所有节点上没有需要保留的数据。三步会删除旧集群和工作负载。不要把示例 UID 用于实际操作，不要在执行时自动取当前 UID 作为删除确认值。

```bash
set -eu
cd /opt/sealos-kit
master=192.168.7.10
worker=192.168.7.20
: "${WORKER_UID:?填入预演已核对的 Worker UID}"
: "${CLUSTER_UID:?填入已核对的 kube-system UID}"
python3 -B -u scripts/cluster.py remove-worker --master-ip "$master" --ip "$worker" \
  --expect-node-uid "$WORKER_UID" --prepare-rejoin </dev/null
python3 -B -u scripts/cluster.py reinstall --master-ip "$master" \
  --expect-cluster-uid "$CLUSTER_UID" </dev/null
python3 -B -u scripts/cluster.py add-worker --master-ip "$master" --ips "$worker" </dev/null
python3 -B -u scripts/cluster.py verify --master-ip "$master" --smoke --k9s-ui </dev/null
```

- 普通移除不生成额外凭据。计划重加时，在移除预演和执行中加 `--prepare-rejoin`。所有 Worker 均移除后才能重装。要求原 SSH 信任可用、OpenSSH 支持 restrict 和 expiry-time，且两机时间准确。
- 移除完成后为该 Worker 单独生成 Ed25519 临时密钥，私钥只存于 Master 的 root 专用目录 `/root/.ssh/sealos-rejoin-<IP>/`。授权仅允许首台 Master 来源，禁用转发和 PTY，按 Worker 本地时间两小时后失效。它仍是特权登录凭据，请保护好 Master。重装前自动实测登录，剩余不到 15 分钟则停止。重装照常删除原部署私钥并生成新密钥。
- `add-worker` 检验已信任的主机密钥、地址和 machine-id，验证新部署私钥确实可登录后，才从 Worker 回收原部署公钥和临时授权并删除本地临时目录。遗留的更早部署公钥可以在移除时用 `--retire-key SHA256:完整指纹` 显式指定，可重复。只匹配原 Master IP、固定授权选项、Ed25519、sealos-default 注释及已核实指纹，不触碰普通登录密钥。不要将云主机登录密钥作为回收目标。
- 已准备重加时不支持 `add-worker --plan`。超时后用可信的 `--bootstrap-key` 和 `--host-fingerprint` 重新授权。若取消重加，请核实 job.json 中对应的临时公钥后撤销该行并清理专用临时目录。时间限制只自动失效授权，不会替代文件清理。
- 非 systemd-resolved 节点在首次启动前用临时 systemd 配置选择本地解析器。入群后移除临时配置，持久设置仅写入本机 kubelet。等待 containerd 和 CRI 都可用，再导入离线镜像。仅对 ctr/crictl 启动时的 ETXTBSY 有界重试。若仍冲突，导入线程会再次核对目标 machine-id 和制品摘要，并且仅重试一次该节点的镜像导入。其他错误仍保留扩容记录，禁止直接重复 add。
- 新节点 kubelet 在首次启动前等待本次离线镜像全部核验通过，避免系统 Pod 早于本地导入触发公网拉取。临时 systemd 配置将单次启动超时设为 180 秒，收尾时验证原文后撤销，不改已有节点。持续检查 API 时对短暂的 readyz 抖动限时等待。lvscare 静态 Pod 可能沿用旧日志序号，诊断时请比较运行起始时间和计数变化，保留历史日志。

### 验收和故障恢复

```bash
# 只读检查
python3 scripts/cluster.py verify --master-ip 192.168.7.10

# 额外按节点验证 Pod、Service DNS、Ingress 80/443 和 NodePort 30080/30443
python3 scripts/cluster.py verify --master-ip 192.168.7.10 --smoke --k9s-ui
```

`verify` 报告首台 Master 上的 K9s 安装状态，旧集群未安装 K9s 时仍能继续验收。可选的 `--k9s-ui` 会在隔离的只读伪终端核对节点和系统 Pod 名称，适用于能在单屏显示全部目标的小集群。它检查 API、主机身份、全部节点 Ready、kubelet 服务端证书、控制面静态 Pod、etcd 成员和端点、Helm 版本、关键工作负载、CSI 注册、首台 Master 的插件镜像和每台节点的实时指标。`--smoke` 使用已有镜像和 `imagePullPolicy: Never`，要求返回 HTTP 200 及本轮随机标记。测试会创建并清理独立的 `sealos-test-*` 命名空间。若被强制中断，核对输出中的命名空间再清理。默认网络测试不涉及持久卷读写或真实业务流量。

若已有供测试使用的 NFSv4.1 可写共享，且所有节点都能挂载，执行以下可选验收。服务端需要允许匿名非 root 用户写入动态创建的目录。

```bash
python3 scripts/cluster.py verify --master-ip 192.168.7.10 \
  --nfs-server 192.168.7.30 --nfs-share /test
```

测试使用独立的随机命名空间和 StorageClass 创建 32 MiB RWX PVC。Master 写入后删除原 Pod，逐台 Worker 重挂读取同一标记。没有 Worker 时在 Master 重挂。完成后核对 PV 回收并清理测试资源。中断时按输出的 sealos-csi-* 名称核对回收情况。使用系统服务运行测试时脚本显式指定管理员 kubeconfig。

| 场景 | 处理方式 |
| --- | --- |
| 预检、依赖或 SSH 准备失败 | 修复报错，确认主机仍为空白，再执行原命令 |
| 首节点安装中断且存在 bootstrap.pending.json | 排查日志后执行 `python3 scripts/cluster.py resume --master-ip 192.168.7.10`。已有 install.pending 时原脚本只继续确认控制面，已有 cluster.uid 时跳过初始化。续装可再次执行 Helm upgrade |
| 扩容中断且存在 add.pending.json | 先核查 Clusterfile、`kubectl get nodes -o wide`、`kubectl get csr` 和 etcd。确认所有目标已正确加入且保留暂存目录后，运行 `python3 scripts/cluster.py finish-add --master-ip 192.168.7.10` 重试镜像导入、证书处理和验收 |
| 只有部分目标加入，或 Sealos 与 Kubernetes 清单不一致 | 停止自动化，保留状态和日志，按实际成员状态处理。脚本不会自动 reset、回滚 etcd 或重复执行 add |

## 制作离线交付包

在备料机从仓库根目录执行，使用 Python 3.9+。Git 源码不包含大镜像。需要已有的 [v1.0.0 原始制品](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.0.0) 或其解包目录。如果发布页只有版本说明，请使用保存的原始 tar.gz 或从首节点复用 `/opt/sealos-k8s-offline`。打包器验证固定的原始归档或内层清单和全部文件，仅复制清单内路径。

```bash
# 使用本地原包，联网下载并校验 K9s、6 个 Ubuntu DEB 和 17 个 Rocky RPM
python3 scripts/build-kit.py --release ./sealos-k8s-offline-amd64.tar.gz --download

# 备选方式，已有原始解包目录、K9s 官方归档、DEB 与 RPM 缓存，全程不联网
python3 scripts/build-kit.py --base-dir /opt/sealos-k8s-offline \
  --k9s-archive /mnt/offline/k9s_Linux_amd64.tar.gz \
  --debs /var/cache/apt/archives --rpms /mnt/offline/rocky-rpms -o sealos-rebuilt.tar

# 已经保有 v1.0.0 原目录的主机可以只接收增量包
python3 scripts/build-kit.py --overlay --download
```

`--download` 仅用于备料机，下载固定摘要的 [K9s v0.60.0 Linux amd64 归档](https://github.com/derailed/k9s/releases/download/v0.60.0/k9s_Linux_amd64.tar.gz) 和两套主机依赖。使用 `--k9s-archive` 可直接提供本地 K9s 原包。归档保存在 `tools/k9s_Linux_amd64.tar.gz`，由 `scripts/k9s_tool.py` 固定归档和程序的 SHA-256。Ubuntu 下载源支持 `--mirror https://镜像站/ubuntu`。目标机不需要运行打包器。`--debs` 根据摘要匹配已有的六个包，不会将缓存里的其他包带入交付物。需要额外传递依赖时，使用 `--host-packages DIR` 指定自行准备和验证过的完整系统依赖集，替换默认依赖。DIR 包含三行的 `HOST-OS.txt`（ID、VERSION_ID、uname -m）、`packages/*.deb` 或 `packages/*.rpm` 及覆盖这些文件的相对路径 `SHA256SUMS`。其他发行版要独立验证内核、包管理器和依赖，不能直接混用 Ubuntu 软件包。

打包时使用 `--download` 或提供 `--rpms DIR` 自动包含 Rocky 9.0 配套依赖。两者都省略时保留原单系统离线构建方式。混合包中 `host-packages/` 为首台 Master 使用的主依赖，额外依赖位于 `host-profiles/<ID>-<VERSION_ID>-<架构>/host-packages/`。用 `--extra-host-packages DIR` 加入额外的已校验系统依赖，可重复传入，每个系统指纹仅允许一套。其他 Rocky 小版本或系统库组合需要单独备料并验证。

`scripts/rocky-9.0-x86_64.lock` 固定了这次 Rocky 云镜像的 RPM 路径和摘要。该镜像报告 9.0，部分已装库来自 EL9.3。清单包含匹配这组库的 openldap-compat、sssd-nfs-idmap 和签名的 socat。可用 `--rocky-mirror` 指定保留相同目录结构的镜像站。建议保存完整缓存以免上游版本轮换。Worker 必须已经信任发行版签名密钥。预检使用 rpmkeys 和关闭所有仓库及插件的 DNF 测试事务，匹配的已装版本复用，不自动替换冲突版本。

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
