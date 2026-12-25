# v1.8.1 离线文件与校验清单

从同一行下载文件及校验文件，在备料机放入同一目录。也可以使用仓库中的 [SHA256SUMS](SHA256SUMS) 一次核对五个文件。

| 文件 | 字节 | SHA256 校验文件 |
| --- | ---: | --- |
| [k8s.py](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/k8s.py) | 410,745 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/k8s.py.sha256) · [查看](k8s.py.sha256) |
| [sealos_5.1.1_linux_amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/sealos_5.1.1_linux_amd64.tar.gz) | 77,489,647 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/sealos_5.1.1_linux_amd64.tar.gz.sha256) · [查看](sealos_5.1.1_linux_amd64.tar.gz.sha256) |
| [kubernetes-v1.33.6.tar](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/kubernetes-v1.33.6.tar) | 362,336,256 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/kubernetes-v1.33.6.tar.sha256) · [查看](kubernetes-v1.33.6.tar.sha256) |
| [k8s-addons-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/k8s-addons-amd64.tar.gz) | 788,765,677 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/k8s-addons-amd64.tar.gz.sha256) · [查看](k8s-addons-amd64.tar.gz.sha256) |
| [linux-packages-amd64.tar.gz](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/linux-packages-amd64.tar.gz) | 2,652,898 | [下载](https://github.com/chenzhibin-246/sealos-k8s-addon/releases/download/v1.8.1/linux-packages-amd64.tar.gz.sha256) · [查看](linux-packages-amd64.tar.gz.sha256) |

```bash
sha256sum -c SHA256SUMS
```

Linux 依赖包内含 `linux-packages/deb/`、`linux-packages/rpm/` 与 24 项内层摘要。无需预先解包。详见[新机首装说明](../../README.md#使用官方包自选版本)。

本版入口可通过 `--split-release v1.8.1` 自动获取四个独立归档。已有本地分包可用 `--offline-dir`。见[自动下载](../../README.md#从-github-获取四个分包)和[专用双节点集群重建](../../README.md#分包重建双节点集群)。
