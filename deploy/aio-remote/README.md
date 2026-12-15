# 在 192.168.1.202 上部署 AIO Provisioner

适用于单节点 k3s 或 Kubernetes。远端需要本仓库的 deploy/aio-remote 和 docker/provisioner，保持相对路径。以下命令在远端 deploy/aio-remote 下运行。

1. 准备 deer-flow 命名空间和专用 kubeconfig。使用容器可达且证书匹配的 Kubernetes API 地址，不能使用容器内的 localhost。将 CA 和认证材料内嵌在文件中，按 [Provisioner 文档](../../docker/provisioner/README.md) 配置权限。
2. 将 Gateway 的数据目录共享到节点，确保 threads、用户文件和技能目录在两端对应同一份数据。先验证双向读写以及技能文件可读。仅在受保护的私网使用 HTTP，限制管理端口 18090 和沙箱动态 NodePort 仅供 Gateway 等授权来源访问，禁止沙箱间互访。只允许 18090 时不能使用此方案。
3. 在受保护的仓库外文件 /etc/deerflow/aio.env 中配置以下三项。路径为远端绝对路径，密钥用独立随机值，Gateway 进程也要注入同一个 PROVISIONER_API_KEY。

   | 变量 | 内容 |
   | --- | --- |
   | AIO_KUBECONFIG | 专用 kubeconfig 文件路径 |
   | AIO_DATA_ROOT | 节点上的共享数据根目录，下一层为 threads |
   | PROVISIONER_API_KEY | 两端一致的管理密钥 |

4. 先检查配置并构建镜像。沙箱镜像沿用 app.py 的 SANDBOX_IMAGE 默认值，由节点拉取。

   ```sh
   docker compose --env-file /etc/deerflow/aio.env config --quiet
   docker compose --env-file /etc/deerflow/aio.env build
   ```

5. 备份 Gateway 的 config.yaml，等待现有任务结束并保存需要保留的 OpenSandbox 工作区文件。停用占用 18090 的旧服务后执行以下命令。

   ```sh
   docker compose --env-file /etc/deerflow/aio.env up -d --wait
   curl -fsS http://192.168.1.202:18090/health
   ```

6. 用 [sandbox.yaml](sandbox.yaml) 整段替换 Gateway 的顶层 sandbox 配置，重启 Gateway。用新会话读取上传文件，在 /mnt/user-data/outputs 写入文件并从前端下载核对。再用另一会话确认文件隔离。健康检查只验证管理服务。

回退时先结束 AIO 任务并释放沙箱，运行 `docker compose --env-file /etc/deerflow/aio.env down`，恢复旧服务和 Gateway 配置后重启 Gateway。Compose 不负责删除集群中的沙箱 Pod 和 Service。
