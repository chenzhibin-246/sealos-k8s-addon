# v1.10.1 离线部署文件

**已有 Rocky 9.0 单节点集群**若只需[修复 NFS 辅助服务或复验](../../docs/DEPLOYMENT.md#nfs-recovery)，下载第一行的脚本和校验文件并放到独立目录，保留原安装工作目录。先用 `setup-nfs --check-only` 预检，确认后再用 `--verify-rw`。默认操作不会重启运行中的 NFS 主服务。

**新机安装**从 [v1.10.1 Release](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.10.1) 下载下表前五行的文件和同名校验文件，共 10 个。单机和双机首装用同一套文件。PDF 手册及其校验文件可保留在操作电脑上。

| 文件 | 内容 | 字节 | SHA256 |
| --- | --- | ---: | --- |
| [k8s.py](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/k8s.py) | 单文件部署入口 | 523,018 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/k8s.py.sha256) · [查看](k8s.py.sha256) |
| [sealos_5.1.1_linux_amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/sealos_5.1.1_linux_amd64.tar.gz) | Sealos 5.1.1 | 77,489,647 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/sealos_5.1.1_linux_amd64.tar.gz.sha256) · [查看](sealos_5.1.1_linux_amd64.tar.gz.sha256) |
| [kubernetes-v1.33.6.tar](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/kubernetes-v1.33.6.tar) | Kubernetes v1.33.6 OCI 镜像 | 362,336,256 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/kubernetes-v1.33.6.tar.sha256) · [查看](kubernetes-v1.33.6.tar.sha256) |
| [k8s-addons-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/k8s-addons-amd64.tar.gz) | K9s、Helm、四套 Chart、配置和镜像 | 788,765,677 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/k8s-addons-amd64.tar.gz.sha256) · [查看](k8s-addons-amd64.tar.gz.sha256) |
| [linux-packages-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/linux-packages-amd64.tar.gz) | Ubuntu DEB、Rocky RPM 和 NFS 验收工具 | 2,652,898 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/linux-packages-amd64.tar.gz.sha256) · [查看](linux-packages-amd64.tar.gz.sha256) |
| [sealos-k8s-addon-v1.10.1-deployment.pdf](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/sealos-k8s-addon-v1.10.1-deployment.pdf) | 部署者手册，43 页 | 9,378,759 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/sealos-k8s-addon-v1.10.1-deployment.pdf.sha256) · [查看](sealos-k8s-addon-v1.10.1-deployment.pdf.sha256) |

## 核对安装文件

[下载 SHA256SUMS](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.10.1/SHA256SUMS)，与[仓库里的同版清单](SHA256SUMS) 核对。清单包含脚本和四个安装包。在 Linux 上进入文件所在目录执行以下命令。

```bash
sha256sum -c SHA256SUMS
```

五个文件均为 OK 后，保留原始文件名和同名校验文件。请勿解包。若另下载了 PDF 和它的校验文件，在两者所在目录执行 `sha256sum -c sealos-k8s-addon-v1.10.1-deployment.pdf.sha256`。

## 选择部署路线

- [单机首装](../../docs/DEPLOYMENT.md#p06) 用 `install --offline-dir`，支持 Ubuntu 22.04 和 Rocky Linux 9.0 x86_64。从正式任务目录的 `sealos-kit/k8s.py` [原地增加 Worker 或 Master](../../docs/DEPLOYMENT.md#p14)，保留原集群。
- [Rocky 单机存储](../../docs/DEPLOYMENT.md#rocky-nfs) 可在首装时配置 XFS、NFS Server 和默认 StorageClass。已有集群使用 `setup-nfs`，先加 `--check-only`。仅在确认独立空盘身份与数据可清除后才传入 `--format-empty-disk`。
- [双机首装](../../docs/DEPLOYMENT.md#p09) 使用 Ubuntu 22.04 Master 和 `fresh --offline-dir`。需要联网备料时支持 `--split-release v1.10.1`。
- [清理和重装](../../docs/DEPLOYMENT.md#p22) 仅支持 Ubuntu 22.04 Master，会删除集群数据，先备份、核对身份并确认范围。[双机重建](../../docs/DEPLOYMENT.md#p23) 仅用于允许销毁的专用测试集群。
- 四份归档和 v1.10.0 的内容相同，已按本版清单校验通过的分包可以复用。请使用本版 `k8s.py` 和对应校验文件。
