# v1.11.0 离线部署文件

**Ubuntu 22.04 和 Rocky Linux 9.0 x86_64 共用同一套单机安装命令。** 带存储的首装包含 9 个阶段，自动处理 XFS 挂载、本机 NFS Server、默认 StorageClass 以及 PVC 写入、卸载、只读重挂和归档验收。

**从 v1.10.1 更新离线介质**时，复用 Sealos、Kubernetes 和插件三个归档及其校验文件。请替换 [k8s.py](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py)、[入口校验文件](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py.sha256)、[Linux 依赖分包](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/linux-packages-amd64.tar.gz) 和 [分包校验文件](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/linux-packages-amd64.tar.gz.sha256)。若使用总校验清单，一并更新 [SHA256SUMS](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/SHA256SUMS)。

**新机安装**请从 [正式发布页](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/tag/v1.11.0) 下载下表前五行的文件和同名校验文件，共 10 个。可在操作电脑保留最后一行的 PDF 和校验文件。新主机无需现场制作离线包。

| 文件 | 内容 | 字节 | SHA256 |
| --- | --- | ---: | --- |
| [k8s.py](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py) | Python 3.9+ 单文件部署入口 | 537,275 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s.py.sha256) · [查看](k8s.py.sha256) |
| [sealos_5.1.1_linux_amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos_5.1.1_linux_amd64.tar.gz) | Sealos 5.1.1 | 77,489,647 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos_5.1.1_linux_amd64.tar.gz.sha256) · [查看](sealos_5.1.1_linux_amd64.tar.gz.sha256) |
| [kubernetes-v1.33.6.tar](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/kubernetes-v1.33.6.tar) | Kubernetes v1.33.6 OCI 镜像 | 362,336,256 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/kubernetes-v1.33.6.tar.sha256) · [查看](kubernetes-v1.33.6.tar.sha256) |
| [k8s-addons-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s-addons-amd64.tar.gz) | Helm、K9s、Cilium、Ingress、Metrics Server 和 NFS CSI | 788,765,677 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/k8s-addons-amd64.tar.gz.sha256) · [查看](k8s-addons-amd64.tar.gz.sha256) |
| [linux-packages-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/linux-packages-amd64.tar.gz) | 26 个 Ubuntu DEB 和 17 个 Rocky RPM | 15,667,901 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/linux-packages-amd64.tar.gz.sha256) · [查看](linux-packages-amd64.tar.gz.sha256) |
| [sealos-k8s-addon-v1.11.0-deployment.pdf](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos-k8s-addon-v1.11.0-deployment.pdf) | 中文部署手册，43 页 | 9,771,810 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/sealos-k8s-addon-v1.11.0-deployment.pdf.sha256) · [查看](sealos-k8s-addon-v1.11.0-deployment.pdf.sha256) |

## 核对安装文件

将 [SHA256SUMS](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.11.0/SHA256SUMS) 与[仓库同版清单](SHA256SUMS)比对后，在安装文件所在目录执行下列命令。五项都应为 `OK`。总清单覆盖脚本和四个分包，手册单独校验。

```bash
sha256sum -c SHA256SUMS
sha256sum -c sealos-k8s-addon-v1.11.0-deployment.pdf.sha256
```

## 选择部署路线

- [单机预检及安装](../../docs/DEPLOYMENT.md#p06) 使用 `install --offline-dir`。单机预检共 6 阶段，仅底座安装共 8 阶段。
- [单机存储](../../docs/DEPLOYMENT.md#local-nfs) 使用 `--data-disk`、`--nfs-mount-path`、`--nfs-server-ip` 和 `--storage-class`。先用 `--check-only`，只有已独立核实能初始化的空盘才指定序列号。已有集群用 `setup-nfs`，不要重跑首装。
- [双机首装](../../docs/DEPLOYMENT.md#p09) 使用 Ubuntu 22.04 Master 和 `fresh --offline-dir`，也可用 `--split-release v1.11.0` 联网备料。
- [已有集群扩容](../../docs/DEPLOYMENT.md#p14) 请保留整个原始任务目录。常驻 NFS 默认仅授权本机，增加节点前先规划共享访问和验收。
- [已有集群修复及验收](../../docs/DEPLOYMENT.md#nfs-recovery) 使用 `setup-nfs --check-only` 核对配置，确认后可用 `--verify-rw` 实测。归档仍占用原盘容量，请单独备份。
- [清理和重装](../../docs/DEPLOYMENT.md#p22) 只支持 Ubuntu 22.04 Master，会删除集群数据。执行前备份并复核身份和范围。
