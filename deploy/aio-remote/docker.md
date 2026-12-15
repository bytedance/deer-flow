# dcu2 上的单 Gateway Docker 部署

此部署使用框架的 AioSandboxProvider 和 RemoteSandboxBackend。与同目录 Kubernetes 方案独立，保留 OpenSandbox 的 18090。仅用于可信的单用户开发机，SSH 隧道本地端口上的 AIO 数据接口没有单独鉴权。

在远端将 docker_provisioner.py 放到 ~/deerflow-aio，使用独立随机密钥文件 ~/deerflow-aio/api-key，目录和文件仅部署用户可访问。将 deerflow-aio.service 放到 ~/.config/systemd/user，执行以下命令。部署账号需要 Docker 访问权及本地 AIO 1.11.0 镜像。

```sh
systemctl --user daemon-reload
systemctl --user enable --now deerflow-aio
```

本机运行 `bash deploy/aio-remote/tunnel.sh` 并保持连接。WSL 需要能访问 Windows 的回环端口。连接中断或重启后重新运行。18100 用于管理，18101 到 18108 供最多八个同时存在的容器使用。远端用户服务随用户会话启动。

在本机私有 config.yaml 中使用以下配置，将占位符替换为实际密钥，重启单进程 Gateway。

```yaml
sandbox:
  use: deerflow.community.aio_sandbox:AioSandboxProvider
  provisioner_url: http://127.0.0.1:18100
  provisioner_api_key: "<独立管理密钥>"
  thread_data_mounts: false
  allow_host_bash: false
```

每个容器使用独立临时目录，不挂载 WSL 的技能、ACP 工作区或飞书凭据。不支持依赖共享目录的流程。销毁容器会清空容器内文件，请先导出需要保留的文件。回退时先释放沙箱并关闭 Gateway，恢复原配置后启动 Gateway，再关闭隧道并在远端执行 `systemctl --user disable --now deerflow-aio`。停止管理服务不会自动删除现存容器。
