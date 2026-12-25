# 开发与交付

源码按职责维护，客户操作入口统一为项目根目录的 `k8s.py`。它只需 Python 标准库。运行时代码及两个内部 Shell 辅助程序都在同一文件内。主机探针经已验证的 SSH 连接从标准输入执行。新节点暂存、移除和重加也使用同一文件。保留内部命令以兼容旧版任务，客户无须直接运行。不要手工修改生成物。

更新内部模块后，重新生成入口并验证一致性。

```bash
python3 -B scripts/singlefile.py -o k8s.py.new &&
  mv k8s.py.new k8s.py
python3 -B -m unittest discover -s tests -v
```

完整包和增量包都在构建时从同一组资源生成 `sealos-kit/k8s.py`。发布前核对独立入口与两个包中的文件摘要完全一致，并对独立入口另附 SHA256。输入镜像不进 Git。旧版基础包和其 SHA256SUMS 保持原样。客户文档见 [README](README.md)。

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

`scripts/rocky-9.0-x86_64.lock` 固定了这次 Rocky 云镜像的 RPM 路径和摘要。该镜像报告 9.0，部分已装库来自 EL9.3。清单包含匹配这组库的 openldap-compat、sssd-nfs-idmap 和签名的 socat。可用 `--rocky-mirror` 指定保留相同目录结构的镜像站。建议保存完整缓存以免上游版本轮换。Worker 必须已经信任发行版签名密钥。预检使用 rpmkeys 和关闭所有仓库及插件的 DNF 测试事务，匹配的已装版本复用，不自动替换冲突版本。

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

原始 [Bash 预检与分步安装脚本](scripts/check-single-node-host.sh) 和 v1.0.0 摘要保持兼容。`scripts/build-kit.py` 负责备料，`scripts/cluster.py` 负责首节点和扩容，`scripts/offline.py` 负责离线制品与节点操作。使用 `python3 -B -m unittest discover -s tests -v` 运行标准库测试。模拟测试覆盖两种角色的命令、顺序、身份和失败保护。上线前仍需在独立空白主机上验证断网安装、真实加节点和故障恢复。
