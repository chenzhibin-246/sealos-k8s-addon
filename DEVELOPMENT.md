# 开发与交付

源码按职责维护，客户操作入口统一为项目根目录的 `k8s.py`。它只需 Python 标准库。运行时代码、内部 Shell 辅助程序和组件摘要清单都在同一文件内。主机探针经已验证的 SSH 连接从标准输入执行。新节点暂存、移除和重加也使用同一文件。保留内部命令以兼容旧版任务，客户无须直接运行。不要手工修改生成物。

更新内部模块后，重新生成入口并验证一致性。

```bash
python3 -B scripts/singlefile.py -o k8s.py.new &&
  mv k8s.py.new k8s.py
python3 -B -m unittest discover -s tests -v
```

完整包和增量包都在构建时从同一组资源生成 `sealos-kit/k8s.py`。发布前核对独立入口与两个包中的文件摘要完全一致，并对独立入口另附 SHA256。输入镜像不进 Git。旧版基础包和其 SHA256SUMS 保持原样。客户文档见 [README](README.md)。

## 供官方包模式复用的组件

`fresh --offline-dir` 可直接复用 v1.6.0 完整包。维护者也可在备料机一次性导出更小的配套组件包，后续更换 CLI 或 Kubernetes 镜像无需再次运行打包器。

```bash
python3 -B scripts/build-kit.py --addons-from /mnt/v1.6.0/sealos-kit-amd64.tar
sha256sum -c sealos-addons-amd64.tar.sha256
```

`scripts/addons.lock` 来自已核验的 v1.6.0 完整包清单，锁定 44 项。构建和安装共用同一份路径和 SHA256 白名单。组件包不含入口、CLI、ClusterImage 或主机检查脚本，不能单独执行。更换配套组件时须审核新摘要、兼容范围、各系统依赖、Chart 和运行时验收，再重新生成入口。客户自选的两份官方归档不进入这份白名单。

`scripts/official.py` 在私有任务目录中复制原始文件并生成版本记录。外层编排、Master 子进程和 Worker 的临时入口依据同一选择重算清单。完整包路径仍按 `base.pins` 校验，拒绝混入 `official.lock`。测试应覆盖两种来源、两个版本选择、损坏的 OCI 层、拒绝重复候选、双机预检失败、零下载和报告。真实环境验收须另外保留两机运行结果及 15 阶段报告。

## 制作离线交付包

在备料机从仓库根目录执行，使用 Python 3.9+。Git 源码不包含大镜像。需要已有的 [v1.0.0 原始制品](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.0.0) 或其解包目录。如果发布页只有版本说明，请使用保存的原始 tar.gz 或从首节点复用 `/opt/sealos-k8s-offline`。打包器验证固定的原始归档或内层清单和全部文件，仅复制清单内路径。

```bash
# 使用本地原包，联网下载并校验 K9s、NFS 验收工具、6 个 Ubuntu 依赖和 17 个 Rocky RPM
python3 scripts/build-kit.py --release ./sealos-k8s-offline-amd64.tar.gz --download

# 备选方式，已有原始解包目录、K9s 官方归档、DEB 与 RPM 缓存，全程不联网
python3 scripts/build-kit.py --base-dir /opt/sealos-k8s-offline \
  --k9s-archive /mnt/offline/k9s_Linux_amd64.tar.gz \
  --nfs-deb /mnt/offline/nfs-kernel-server_2.6.1-1ubuntu1.2_amd64.deb \
  --debs /var/cache/apt/archives --rpms /mnt/offline/rocky-rpms -o sealos-rebuilt.tar

# 已经保有 v1.0.0 原目录的主机可以只接收增量包
python3 scripts/build-kit.py --overlay --download
```

`--download` 仅用于备料机，下载固定摘要的 [K9s v0.60.0 Linux amd64 归档](https://github.com/derailed/k9s/releases/download/v0.60.0/k9s_Linux_amd64.tar.gz) 和两套主机依赖。使用 `--k9s-archive` 可直接提供本地 K9s 原包。归档保存在 `tools/k9s_Linux_amd64.tar.gz`，由 `scripts/k9s_tool.py` 固定归档和程序的 SHA-256。Ubuntu 下载源支持 `--mirror https://镜像站/ubuntu`。目标机不需要运行打包器。`--debs` 根据摘要匹配已有的六个包，不会将缓存里的其他包带入交付物。需要额外传递依赖时，使用 `--host-packages DIR` 指定自行准备和验证过的完整系统依赖集，替换默认依赖。DIR 包含三行的 `HOST-OS.txt`（ID、VERSION_ID、uname -m）、`packages/*.deb` 或 `packages/*.rpm` 及覆盖这些文件的相对路径 `SHA256SUMS`。其他发行版要独立验证内核、包管理器和依赖，不能直接混用 Ubuntu 软件包。

打包时使用 `--download` 或提供 `--rpms DIR` 自动包含 Rocky 9.0 配套依赖。两者都省略时保留原单系统离线构建方式。混合包中 `host-packages/` 为首台 Master 使用的主依赖，额外依赖位于 `host-profiles/<ID>-<VERSION_ID>-<架构>/host-packages/`。用 `--extra-host-packages DIR` 加入额外的已校验系统依赖，可重复传入，每个系统指纹仅允许一套。其他 Rocky 小版本或系统库组合需要单独备料并验证。

`scripts/rocky-9.0-x86_64.lock` 固定了这次 Rocky 云镜像的 RPM 路径和摘要。该镜像报告 9.0，部分已装库来自 EL9.3。清单包含匹配这组库的 openldap-compat、sssd-nfs-idmap 和签名的 socat。可用 `--rocky-mirror` 指定保留相同目录结构的镜像站。建议保存完整缓存以免上游版本轮换。常规扩容要求 Worker 已信任发行版签名密钥。双机正式首装可在严格验证后修复缺失的 Rocky 9 正式公钥。预检使用 rpmkeys 和关闭所有仓库及插件的 DNF 测试事务，匹配的已装版本复用，不自动替换冲突版本。

完整包与增量包均包含 `tools/nfs-kernel-server_2.6.1-1ubuntu1.2_amd64.deb`，独立于六个需要安装的主机依赖。优先使用 `--nfs-deb` 或 `--debs` 下匹配固定摘要的缓存，只有备料机明确加 `--download` 才允许下载。锁定 SHA256 为 `45d38cb8e10bfa42aba149067a6ed31b1741e679a5903f3b3c164b1a93dfc35c`，临时 NFS 服务还会再次核验。构建后尝试 `k8s.py roundtrip --archive` 时必须使用同一构建的入口，完整包及同名校验文件应放在独立的只读来源目录。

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
- `add-worker` 检验已信任的主机密钥、地址和 machine-id，验证新部署私钥确实可登录后，才从 Worker 回收原部署公钥和临时授权并删除本地临时目录。遗留的更早部署公钥可以在移除时用 `--retire-key SHA256:完整指纹` 显式指定，可重复。只匹配原 Master IP、固定授权选项、Ed25519、sealos-default 注释及已核实指纹，不触碰普通登录密钥。不要将云主机登录密钥作为回收目标。
- 已准备重加时不支持 `add-worker --plan`。超时后用可信的 `--bootstrap-key` 和 `--host-fingerprint` 重新授权。若取消重加，请核实 job.json 中对应的临时公钥后撤销该行并清理专用临时目录。时间限制只自动失效授权，不会替代文件清理。
- 非 systemd-resolved 节点在首次启动前用临时 systemd 配置选择本地解析器。入群后移除临时配置，持久设置仅写入本机 kubelet。等待 containerd 和 CRI 都可用，再导入离线镜像。仅对 ctr/crictl 启动时的 ETXTBSY 有界重试。若仍冲突，导入线程会再次核对目标 machine-id 和制品摘要，并且仅重试一次该节点的镜像导入。其他错误仍保留扩容记录，禁止直接重复 add。
- 新节点 kubelet 在首次启动前等待本次离线镜像全部核验通过，避免系统 Pod 早于本地导入触发公网拉取。临时 systemd 配置将单次启动超时设为 180 秒，收尾时验证原文后撤销，不改已有节点。持续检查 API 时对短暂的 readyz 抖动限时等待。lvscare 静态 Pod 可能沿用旧日志序号，诊断时请比较运行起始时间和计数变化，保留历史日志。

## 开发和测试

`scripts/fresh.py` 编排新机两节点首装，`scripts/rocky.py` 负责受限的发行版密钥修复。两者由 `scripts/singlefile.py` 内嵌。`fresh` 复用 `roundtrip.py` 的报告、互斥锁、临时网络规则和验收方法，使用独立的阶段表，不复用删除重装流程。正式首装的系统信任变更仅发生在签名、RPM 清单副本和依赖预演全部通过后。限制在匹配的 Rocky 9.0 x86_64 配置，要求 GnuPG 和 SQLite RPM 数据库。`--check-only`、普通 `check` 及扩容预演均不会导入公钥。

发布验证应使用新构建的独立入口及配套完整包，分别覆盖 Master 本地介质与 `--source-on-worker` 两种来源。用无部署记录的主机先测 `fresh --check-only`，再运行一次正式 `fresh --archive`。检查 `state.json` 总结果、15 项退出码、两端隔离复测、K9s 节点与 Pod 视图、跨机 RWX 读写回收、Ingress 连续探测及临时目录清理。故障测试应覆盖错误指纹、错误摘要、损坏签名、第二台机器开启隔离失败及加入失败，不得自动重复变更。

[Bash 预检与分步安装脚本](scripts/check-single-node-host.sh) 随完整包构建，原始 v1.0.0 输入仍需匹配原摘要。`scripts/build-kit.py` 负责备料，`scripts/cluster.py` 负责首节点和扩容，`scripts/offline.py` 负责离线制品与节点操作。使用 `python3 -B -m unittest discover -s tests -v` 运行标准库测试。模拟测试覆盖两种角色的命令、顺序、身份和失败保护。上线前仍需在独立空白主机上验证断网安装、真实加节点和故障恢复。

## 在完整包构建时调整 Sealos CLI 版本

以下仅用于维护者发布自定义完整包。客户仅需在新机更换 CLI 或 Kubernetes 镜像时，使用 [官方包目录模式](README.md#使用官方包自选版本) 即可。

应用版本由下载命令的 `--version` 指定。基础包中的 Sealos CLI 有独立的版本和 SHA256。默认构建读取已校验的基础清单中的唯一客户端。构建时会把当前主机检查脚本写入私有副本，并把派生清单的摘要写入单文件。原始基础目录和它的信任摘要保持不变。

更换 CLI 时只在备料机为两个生成命令传入相同的参数。下例的 `CLI` 指向已核验来源的 `sealos_<版本>_linux_amd64.tar.gz`，`CLI_SHA256` 来自独立可信渠道。其余系统依赖、K9s 和 NFS 备料沿用前文选项。

```bash
set -eu
opts=(--sealos-archive "${CLI:?请指定本地 Sealos 压缩包}" --sealos-sha256 "${CLI_SHA256:?请核对官方 SHA256}")
mkdir -p "${OUT:?请指定新目录}"
python3 -B scripts/singlefile.py "${opts[@]}" -o "$OUT/k8s.py"
python3 -B scripts/build-kit.py "${opts[@]}" --base-dir "$BASE" --host-packages "$UBUNTU_DEPS" \
  --extra-host-packages "$ROCKY_DEPS" --k9s-archive "$K9S" --nfs-deb "$NFS_DEB" -o "$OUT/sealos-kit-amd64.tar"
tar -xOf "$OUT/sealos-kit-amd64.tar" sealos-kit/k8s.py | cmp - "$OUT/k8s.py"
(cd "$OUT" && sha256sum k8s.py > k8s.py.sha256)
```

构建时更换客户端不允许使用 `--overlay`，旧的基础包无法满足新入口的摘要要求。归档名、包内可执行文件报告的版本、已安装 CLI 的版本及清单必须相符。不能靠修改文件名或跳过校验替换版本。升级现有集群前须独立验证新 CLI 的 Clusterfile、初始化、扩容与重置行为。生成安装包不会升级现有控制面。
