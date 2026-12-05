# 知识中心套件 / DeerFlow Knowledge Suite

**这是一个把 [WeKnora](https://github.com/Tencent/WeKnora) 知识库接入 [DeerFlow](https://github.com/bytedance/deer-flow) 的扩展。** 在「扩展 → 知识中心」管理 WeKnora 的库、文档和模型，在聊天中选择要检索的知识范围。不用在两个界面之间切换。WeKnora 仍负责存储、解析和检索文档。

> **数据库要求：本扩展必须使用 PostgreSQL（已验证 PostgreSQL 16），不能用 SQLite 替代。**
> 通过 `KNOWLEDGE_PLATFORM_DATABASE_URL` 指定数据库，可复用 DeerFlow 已有的 PostgreSQL 库。扩展在 `knowledge_platform.state` 表中保存 WeKnora 连接与权限策略。

### 支持的功能

- **知识库管理**：**管理员**可新建、编辑和删除知识库，配置 RAG / Wiki 索引、模型绑定和分块设置。**用户**可浏览获准访问的知识库。
- **文档与解析**：**管理员**可批量上传文件或文件夹，录入和编辑手工文档，管理标签、查看解析进度，并在适用时取消或重新解析。**用户**可浏览获准访问的文档，查看文档分块和标签。
- **Wiki 与图谱**：**管理员**可编辑 Wiki 页面、管理目录、查看和恢复历史版本，以及执行 Wiki 维护。**用户**可在已启用 Wiki 且获准访问的知识库中浏览页面、目录和图谱。
- **模型管理**：**管理员**可新建、编辑和删除文本、向量及重排模型，测试连接和更新模型的 API Key。
- **检索设置**：**管理员**可配置 WeKnora 空间的向量和关键词召回、混合排序融合、默认重排模型及重排阈值。**用户**可按当前检索策略查询获准访问的知识库。
- **聊天检索**：**管理员和用户**可在聊天中选择全部获准访问的知识库、指定知识库或文档，也可以关闭本次聊天的知识库检索。

## 界面实拍与对比

截图按使用流程排列，点击可查看原图。

### 1. 与官方对比

官方对照使用 [DeerFlow 上游 `27693b1`](https://github.com/bytedance/deer-flow/commit/27693b167dd2287a6c6450f0d1bfdc660dac2623) 源码原样构建的四个扩展：`knowledge-center` 0.1.0、`knowledge-platform` 0.1.0、`knowledge-management` 0.1.0、`weknora` 0.1.1。官方对照在独立 Docker 环境中连接 WeKnora v0.8.3 的演示库；两组截图使用同主题演示数据。

#### 知识库入口与建库

| DeerFlow 官方四扩展 | Knowledge Suite |
|  :---: | :---:  |
| 选择已映射的空间和知识库，界面显示上游库 ID<br><a href="assets/readme/official/01-knowledge-center.jpg"><img src="assets/readme/official/01-knowledge-center.jpg" alt="选择已映射的空间和知识库，界面显示上游库 ID" width="380"></a> | 按名称浏览知识库，管理员可直接建库<br><a href="assets/readme/current/01-library-overview.jpg"><img src="assets/readme/current/01-library-overview.jpg" alt="按名称浏览知识库，管理员可直接建库" width="380"></a> |

| Knowledge Suite · 建库 | Knowledge Suite · 模型绑定 |
|  :---: | :---:  |
| 选择 RAG / Wiki 索引<br><a href="assets/readme/current/02-create-library.jpg"><img src="assets/readme/current/02-create-library.jpg" alt="选择 RAG / Wiki 索引" width="380"></a> | 绑定摘要模型与向量模型<br><a href="assets/readme/current/03-library-model-binding.jpg"><img src="assets/readme/current/03-library-model-binding.jpg" alt="绑定摘要模型与向量模型" width="380"></a> |

#### 文档导入与处理状态

| DeerFlow 官方四扩展 | Knowledge Suite |
|  :---: | :---:  |
| 单文件上传，界面标注最大 16 MiB<br><a href="assets/readme/official/02-file-upload.jpg"><img src="assets/readme/official/02-file-upload.jpg" alt="单文件上传，界面标注最大 16 MiB" width="380"></a> | 从同一入口上传文档或文件夹<br><a href="assets/readme/current/12-document-upload-options.jpg"><img src="assets/readme/current/12-document-upload-options.jpg" alt="从同一入口上传文档或文件夹" width="380"></a> |

| 官方四扩展 · 刷新或查询前 | 官方四扩展 · 刷新或查询后 |
|  :---: | :---:  |
| 录入后返回排队状态<br><a href="assets/readme/official/03-submission-snapshot.jpg"><img src="assets/readme/official/03-submission-snapshot.jpg" alt="录入后返回排队状态" width="380"></a> | 手动刷新后显示处理中、可检索<br><a href="assets/readme/official/04-status-refresh.jpg"><img src="assets/readme/official/04-status-refresh.jpg" alt="手动刷新后显示处理中、可检索" width="380"></a> |
| 重新进入后不显示上次的状态记录<br><a href="assets/readme/official/06-reopened-without-history.jpg"><img src="assets/readme/official/06-reopened-without-history.jpg" alt="重新进入后不显示上次的状态记录" width="380"></a> | 输入上游文档 ID，重新查到已完成<br><a href="assets/readme/official/07-status-by-document-id.jpg"><img src="assets/readme/official/07-status-by-document-id.jpg" alt="输入上游文档 ID，重新查到已完成" width="380"></a> |

| Knowledge Suite · 处理轨迹 | Knowledge Suite · 文档详情 |
|  :---: | :---:  |
| 从文档进入处理轨迹<br><a href="assets/readme/current/10-parse-timeline.jpg"><img src="assets/readme/current/10-parse-timeline.jpg" alt="从文档进入处理轨迹" width="380"></a> | 在文档详情中查看摘要和分块<br><a href="assets/readme/current/11-document-chunks.jpg"><img src="assets/readme/current/11-document-chunks.jpg" alt="在文档详情中查看摘要和分块" width="380"></a> |

#### Wiki 与图谱

官方知识中心提示当前连接不支持条目编辑、版本记录与图谱浏览。Knowledge Suite 可以从 Wiki 索引打开正文，查看页面间的引用与一跳邻域；这里展示的是 **Wiki 页面链接图**。两端的图谱总览见下方「与 WeKnora 对比」。

| Wiki 索引 | Wiki 正文 | 图谱邻域 |
|  :---: | :---: | :---:  |
| 按目录浏览 Wiki<br><a href="assets/readme/current/13-wiki-index.jpg"><img src="assets/readme/current/13-wiki-index.jpg" alt="按目录浏览 Wiki" width="248"></a> | 查看正文和反向链接<br><a href="assets/readme/current/14-wiki-page.jpg"><img src="assets/readme/current/14-wiki-page.jpg" alt="查看正文和反向链接" width="248"></a> | 查看「工单流转」的一跳邻域<br><a href="assets/readme/current/16-wiki-graph-neighborhood.jpg"><img src="assets/readme/current/16-wiki-graph-neighborhood.jpg" alt="查看「工单流转」的一跳邻域" width="248"></a> |

#### 模型管理与检索设置

以下为 Knowledge Suite 界面。

| 模型列表 | 新建模型 | 编辑模型 |
|  :---: | :---: | :---:  |
| 浏览文本、向量和重排模型<br><a href="assets/readme/current/04-model-management.jpg"><img src="assets/readme/current/04-model-management.jpg" alt="浏览文本、向量和重排模型" width="248"></a> | 选择模型类型与服务商<br><a href="assets/readme/current/06-model-create.jpg"><img src="assets/readme/current/06-model-create.jpg" alt="选择模型类型与服务商" width="248"></a> | 查看凭据状态并输入新的 API Key<br><a href="assets/readme/current/05-model-edit.jpg"><img src="assets/readme/current/05-model-edit.jpg" alt="查看凭据状态并输入新的 API Key" width="248"></a> |

| 检索设置 | 高级融合 |
|  :---: | :---:  |
| 配置召回参数和重排<br><a href="assets/readme/current/07-retrieval-settings.jpg"><img src="assets/readme/current/07-retrieval-settings.jpg" alt="配置召回参数和重排" width="380"></a> | 展开高级融合<br><a href="assets/readme/current/08-retrieval-fusion.jpg"><img src="assets/readme/current/08-retrieval-fusion.jpg" alt="展开高级融合" width="380"></a> |

#### 聊天检索

| 官方四扩展 · 选择范围 | Knowledge Suite · 选择范围 | Knowledge Suite · 检索结果 |
|  :---: | :---: | :---:  |
| 指定知识库和文件<br><a href="assets/readme/official/05-chat-document-scope.jpg"><img src="assets/readme/official/05-chat-document-scope.jpg" alt="指定知识库和文件" width="248"></a> | 展开所选知识库的文件范围<br><a href="assets/readme/current/17-chat-scope-file.jpg"><img src="assets/readme/current/17-chat-scope-file.jpg" alt="展开所选知识库的文件范围" width="248"></a> | 从指定文件检索并给出来源<br><a href="assets/readme/current/18-chat-retrieval.jpg"><img src="assets/readme/current/18-chat-retrieval.jpg" alt="从指定文件检索并给出来源" width="248"></a> |

### 2. 与 WeKnora 对比

#### 新建知识库

在 DeerFlow 中创建「巡检运行手册 · 同步演示」后，首次刷新 WeKnora 的知识库列表就看到了同一条记录。Knowledge Suite 直接调用 WeKnora API，无需额外导入或执行同步任务。

| DeerFlow · Knowledge Suite | WeKnora 原生界面 |
|  :---: | :---:  |
| 创建成功后进入新知识库<br><a href="assets/readme/current/sync-02-deerflow-created.jpg"><img src="assets/readme/current/sync-02-deerflow-created.jpg" alt="创建成功后进入新知识库" width="380"></a> | 首次刷新后搜到同一条记录<br><a href="assets/readme/current/sync-03-weknora-after.jpg"><img src="assets/readme/current/sync-03-weknora-after.jpg" alt="首次刷新后搜到同一条记录" width="380"></a> |

#### 文档与 Wiki 图谱

两侧看到的是同一批已解析文档，以及同一知识库的 Wiki 页面链接图。

| DeerFlow · Knowledge Suite | WeKnora 原生界面 |
|  :---: | :---:  |
| 三份 Markdown 文档均已解析<br><a href="assets/readme/current/09-document-list.jpg"><img src="assets/readme/current/09-document-list.jpg" alt="三份 Markdown 文档均已解析" width="380"></a> | 原生文档列表显示同一批文件<br><a href="assets/readme/current/sync-04-weknora-documents.jpg"><img src="assets/readme/current/sync-04-weknora-documents.jpg" alt="原生文档列表显示同一批文件" width="380"></a> |
| Wiki 页面链接图总览<br><a href="assets/readme/current/15-wiki-graph-overview.jpg"><img src="assets/readme/current/15-wiki-graph-overview.jpg" alt="Wiki 页面链接图总览" width="380"></a> | 同一知识库的原生 Wiki 图谱<br><a href="assets/readme/current/sync-05-weknora-wiki-graph.jpg"><img src="assets/readme/current/sync-05-weknora-wiki-graph.jpg" alt="同一知识库的原生 Wiki 图谱" width="380"></a> |

## 安装与启用

准备好 DeerFlow、WeKnora、PostgreSQL 和 `uv`。已验证 Python 3.12、DeerFlow harness 2.3.0-dev / 扩展 API 0.2.13、WeKnora v0.8.3 兼容接口和 PostgreSQL 16。

### 1. 安装扩展

从 DeerFlow 仓库根目录执行。正在从旧插件切换时，先按[兼容切换与配置](#兼容切换与配置)备份并停用旧插件。

```bash
# 将开源插件下载到 DeerFlow 的 examples/ 目录。
git clone https://github.com/rangeegnar/deerflow-extension-knowledge-suite.git examples/deerflow-extension-knowledge-suite

# 进入 backend/，用 DeerFlow 扩展管理器安装。
cd backend
uv run --frozen --no-group extensions deerflow extensions install \
  ../examples/deerflow-extension-knowledge-suite --yes --required

# 返回 DeerFlow 仓库根目录。
cd ..
```

### 2. 配置 WeKnora（首次部署按需初始化）

#### WeKnora 项目

WeKnora 是独立服务。已有可用实例时，直接登录目标空间；首次部署时，在 DeerFlow 仓库外的部署目录下载 [腾讯官方 WeKnora 仓库](https://github.com/Tencent/WeKnora)。本插件已验证 `v0.8.3`：

```bash
git clone --branch v0.8.3 --depth 1 https://github.com/Tencent/WeKnora.git WeKnora
```

进入 `WeKnora/`，按照 [WeKnora 官方 Docker Compose 说明](https://github.com/Tencent/WeKnora/blob/v0.8.3/README_CN.md#使用-docker-compose-部署) 准备 **WeKnora 自己的 `.env`**。使用该版本的镜像时，将其中的 `WEKNORA_VERSION` 设为 `v0.8.3`。

#### 同机 Docker 部署：配置两份 Compose 覆盖文件

当 DeerFlow 和 WeKnora 作为同一台机器上的两个 Compose 项目运行时，**两个仓库各加一份覆盖文件**。它们把 Gateway 和 WeKnora 后端接入同一张网络，原有的 Compose 文件保持不变。Gateway 已经能通过独立的后端地址访问 WeKnora 时，可以跳过共享网络这一步。

先在 Docker 宿主机上创建共享网络：

```bash
docker network inspect deerflow-weknora-link >/dev/null 2>&1 ||
  docker network create deerflow-weknora-link
```

**WeKnora：** 在官方 `docker-compose.yml` 旁边新建 `compose.deerflow.yaml`。保留 WeKnora 原来的内部网络，并在共享网络上给 `app` 加上 `weknora-api` 别名：

```yaml
services:
  app:
    networks:
      WeKnora-network: {}
      deerflow-weknora-link:
        aliases: [weknora-api]

networks:
  deerflow-weknora-link:
    external: true
```

**DeerFlow：** 在 DeerFlow 仓库的 `docker/` 目录下新建 `docker-compose.weknora.yaml`。保留 Gateway 原来的内部网络，并加入同一张共享网络：

```yaml
services:
  gateway:
    networks:
      deer-flow: {}
      deerflow-weknora-link: {}

networks:
  deerflow-weknora-link:
    external: true
```

在 `WeKnora/` 目录用两份文件启动 WeKnora：

```bash
docker compose --env-file .env -f docker-compose.yml -f compose.deerflow.yaml up -d
```

到第 3 步重启 DeerFlow Gateway 时，沿用原来的 Compose 项目名、环境文件和基础配置，把 `-f docker/docker-compose.weknora.yaml` 加在现有 `-f` 文件列表的最后。两边都加载覆盖文件后，Gateway 就可以用 `http://weknora-api:8080` 访问 WeKnora 后端。

启动 WeKnora 后，打开网页登录并切换到要接入 DeerFlow 的空间。

#### 环境变量

将下列配置填到 **DeerFlow 的部署 `.env`** 或 Gateway 的运行环境。两个 API Key 都在上一步选定的 WeKnora 空间里创建。

| 变量 | 从哪里取值 |
| --- | --- |
| `WEKNORA_BASE_URL` | WeKnora 后端的根地址，用 Gateway 能访问的主机名和端口。示例 `http://weknora-api:8080` 要求 Gateway 和 WeKnora 的 `app` 服务加入同一个 Docker 网络，且 `app` 在该网络上的别名是 `weknora-api`。独立部署时填写 Gateway 可访问的后端地址和端口。 |
| `KNOWLEDGE_PLATFORM_DATABASE_URL` | 插件保存连接策略所用的 PostgreSQL 连接串。复用 DeerFlow 的数据库时保留 `${DATABASE_URL}`；使用独立数据库时，填该数据库的连接串。这个值来自 DeerFlow 侧的数据库部署。 |
| `WEKNORA_TENANT_ID` | 在 WeKnora 网页打开 **设置 → 空间信息**，复制当前空间的数字 **空间 ID**。 |
| `WEKNORA_USER_KEY` | 用当前空间的 Owner 账号打开 **设置 → 发布集成 → API 集成 → API Keys**，创建一把「能力授权」Key，授予 **检索知识库**，并选定 DeerFlow 需要读的知识库范围。 |
| `WEKNORA_ADMIN_KEY` | 需要管理功能时，在同一页面再创建一把 Key，按用途授予 **全部权限** ；只做浏览和检索时留空。 |

```dotenv
WEKNORA_BASE_URL=http://weknora-api:8080
KNOWLEDGE_PLATFORM_DATABASE_URL=${DATABASE_URL}
WEKNORA_TENANT_ID=your-weknora-tenant-id
WEKNORA_USER_KEY=your-weknora-user-key
WEKNORA_ADMIN_KEY=your-weknora-admin-key
```

#### 插件配置

把下面的片段合并到 DeerFlow 的 `config.yaml`。使用安装后已有的 `knowledge-suite` 条目，并合并 `knowledge_base` 和 `tools`。只做浏览和检索时，将 `management_enabled` 设为 `false`，管理 Key 可以留空。

```yaml
# Example fragment. Keep the other existing plugin entries and chat settings.
# On a migration, first disable the four legacy plugins while retaining their
# configuration. Copy only the old weknora config mapping under retrieval.
plugins:
  - name: knowledge-suite
    package: deerflow-extension-knowledge-suite
    use: deerflow_extension_knowledge_suite:install
    enabled: true
    required: true
    config:
      # An explicit opt-in; still subject to host roles, PostgreSQL per-connection
      # settings, and separate WeKnora read/management credentials.
      management_enabled: true
      retrieval:
        use_platform_catalog: true
        match_count: 8
        # Omit this setting or set it to false to turn reranking off.
        rerank: true

# Keep your existing knowledge_base entry, or ensure at least these keys:
knowledge_base:
  enabled: true
  scope_selection_enabled: true

# Merge this entry with existing tools; don't add a second knowledge_search.
tools:
  - name: knowledge_search
    group: knowledge
    use: deerflow.knowledge.tools:knowledge_search_tool
    provider: weknora
```

已有连接的部署继续使用原配置。首次部署还没有表或连接时，按[数据库文档](deerflow_extension_knowledge_suite/platform/migrations/postgresql.md#2-初始化-schema-和登记连接)用 `install.sh --init-db-only` 建表并登记连接；安装扩展已经在上一步完成。

### 3. 重启 Gateway

Docker 部署沿用原来的 Compose 项目、环境文件和配置文件，将子命令换成 `up -d --build --no-deps gateway`，让 Gateway 镜像包含刚安装的插件。直接运行 Gateway 的部署，按原方式重启即可。

启动后，打开 **扩展 → 知识中心**，确认能看到 WeKnora 的知识库。

## 兼容切换与配置

1. 备份目标 `config.yaml`，记录旧 `weknora` 的 `config`，再停用原 `knowledge-center`、`knowledge-platform`、`knowledge-management`、`weknora`。
2. 执行安装脚本。对照 [插件配置示例](#插件配置) **合并**配置，不要覆盖整个配置文件。将旧 `weknora.config` 的**内容**原样移入新条目的 `config.retrieval`，包括已配置的检索数量、旧 `spaces` 模式或已有重排设置。新条目不写 `retrieval` 时默认使用 PostgreSQL 平台目录；不要把旧 `spaces` 和 `use_platform_catalog: true` 混用。
3. 原先有管理授权且需要上传、模型管理或变更检索设置时，显式设置 `management_enabled: true`。这不替代宿主管理员身份、原有两个插件权限命名空间、数据库里的管理开关或管理凭据。未开启时知识中心不显示这些管理入口，相关 API 不执行上游管理调用；原平台策略 API 仍受原来的平台权限约束。
4. 原聊天配置继续使用 `knowledge_search`、`provider: weknora` 和 `knowledge_base.scope_selection_enabled`。首次配置且没有这些项时，合并示例中的 `knowledge_base` 与 `tools` 项（不要重复定义同名工具）。配置后由操作者在自己的目标实例上重启 Gateway。
5. 在 **扩展 → 知识中心** 验证库、文档分块和图谱；在聊天的 **知识库范围** 分别试一次全部允许库、指定库/文件以及关闭。设 `retrieval.rerank: true` 开启重排，连接和空间沿用 PostgreSQL 中已登记的配置。WeKnora 选择该空间的重排模型；没有模型时按普通检索顺序返回。省略此项或设为 `false` 即关闭。

对外继续使用 `knowledge-center`、`knowledge-center.v1`、`library`、`/api/extensions/knowledge-platform` 和原有权限命名空间；无需搬迁 PostgreSQL 状态或重建已保存的库/文件范围。

### 更新和恢复

安装的是快照。更新本地源码后，使用
`make extension-upgrade SOURCE=/absolute/path/to/deerflow-extension-knowledge-suite` 更新，
不会重写扩展配置。需要回退时，先 `make extension-disable NAME=knowledge-suite`，
再按备份恢复其他设置并启用原本启用的旧条目，最后重启**目标** Gateway。
包安装、停用和回退均不会删除知识库数据。

正常卸载（`make extension-remove NAME=knowledge-suite`）也保留 PostgreSQL 连接策略。
如果重装 WeKnora 后空间 ID 或地址变了，先更新目标 DeerFlow 的 `.env`，再用
[`--init-db --replace-connection` 重装套件](deerflow_extension_knowledge_suite/platform/migrations/postgresql.md#重装时刷新单连接)。
已安装只想改连接时改用 `--init-db-only --replace-connection`。两种操作都不删表。
这个流程管理一条共享的 WeKnora 连接；多个管理员和多个知识库可以使用同一个空间。

### 文档上传上限（Docker 部署）

知识中心的单文件上限取入口反向代理、插件和 WeKnora 上限中的最小值。本版本插件允许每个文件最多 **50 MiB**（未包含这次调整的旧版仍是 **16 MiB**）。使用 DeerFlow 官方 Docker Nginx 配置、且未为该上传路由单独设限时，请求走通用的 `/api/` 路由，受 [Nginx 默认的 1 MiB 请求体上限](https://nginx.org/en/docs/http/ngx_http_core_module.html#client_max_body_size) 约束。超过后，Nginx 会直接返回 HTTP 413，请求不会到达插件或 WeKnora。

直接修改 DeerFlow 仓库里的 `docker/nginx/nginx.conf`。在 `server { … }` 内、通用的 `location /api/ { … }` 前添加下面这段；如果同一路由已经有单独的规则，只修改其中的 `client_max_body_size`，不要重复添加。不要改整个 `/api/` 的上限，这条规则只影响知识中心上传。

```nginx
location ~ ^/api/extensions/knowledge-platform/spaces/tenant/resources/[A-Za-z0-9_-]+/files$ {
    proxy_pass http://$gateway_upstream;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $forwarded_proto;
    client_max_body_size 50m;
    proxy_request_buffering off;
    proxy_read_timeout 600s;
}
```

保存后，沿用部署时的 Compose 参数（项目名、环境文件和各个配置文件），将子命令换为 `up -d --no-deps --no-build --force-recreate nginx`，只重建 Nginx 容器，让它重新加载宿主机上的模板。然后运行 `docker exec deer-flow-nginx nginx -t` 检查配置，不需要重建 Gateway 镜像。

同时确认 WeKnora 的 `MAX_FILE_SIZE_MB` 不小于 50。安装脚本不会修改 Nginx；如果仍部署旧版插件，只调 Nginx 也无法超过 16 MiB。

## 设计思路

### 将原有四个扩展整合成一个套件

DeerFlow 原有的四个知识扩展按职责拆分，每个扩展解决其中一环：

| 原有扩展 | 负责什么 |
| --- | --- |
| [`knowledge-center`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-knowledge-center) | 提供知识中心页面，调用平台和管理 API，让用户在界面里选择资源、录入文档和查看处理状态。 |
| [`knowledge-platform`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-knowledge-platform) | 管理连接、逻辑空间、成员和资源共享规则，决定谁能使用哪些资源。 |
| [`knowledge-management`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-knowledge-management) | 提供文档录入和上传、解析状态查询、重新解析和取消等管理接口，实际处理交给 WeKnora。 |
| [`weknora`](https://github.com/bytedance/deer-flow/tree/main/examples/deerflow-extension-weknora) | 提供聊天里的只读检索，接入 DeerFlow 的知识库和文档范围选择以及引用展示。 |

这种拆分让每层可以独立演进。要让同一个 WeKnora 空间同时支持知识中心和聊天检索，则需要把对应的扩展分别装好，再对齐连接、凭据和权限。本套件保留这四层的分工，用一个安装入口把它们接到同一条 WeKnora 连接上。

### 参考 DeerFlow 的 Skills 和模型管理方式

这里借鉴的是 DeerFlow 对**共享技能和模型的管理方式**：管理员负责准备和维护共享资源，用户在使用时选择自己有权访问的资源。知识库也按这个方式组织：管理员统一维护共享空间里的知识库、文档和检索设置；用户浏览获准访问的内容，在聊天里按需选择知识库或文档。

例如，管理员更新一份团队手册后，用户在聊天里选中该手册所在的知识库，就能检索其已完成索引的内容。管理员维护的是团队共享资源，用户选择的是自己的检索范围。

### 通过 Gateway 路由对接 WeKnora

插件的主要工作是把 DeerFlow 的界面操作和聊天检索接到 WeKnora API 上。请求先到 DeerFlow Gateway，由插件检查当前用户的身份、资源范围和操作权限，再选择对应的 API Key，把请求转给 WeKnora，并将上游结果转换为页面数据或聊天引用。

以文档上传为例：管理员在 DeerFlow 提交文件，Gateway 把文件转交给 WeKnora，后续解析和索引由 WeKnora 完成；知识中心再通过接口读取进度和结果。两个界面使用同一套 WeKnora 数据：在其中一个界面保存的修改，另一个界面重新读取时会看到。同步来自**共用同一数据源**，PostgreSQL 只保存连接与权限策略。

### 使用两把 WeKnora API Key 分开

- **`WEKNORA_USER_KEY`（读取 Key）**：只授予浏览和检索所需的权限。读取知识库、文档和聊天检索走这把 Key，不会因为调用者是 DeerFlow 管理员就改用管理 Key。
- **`WEKNORA_ADMIN_KEY`（管理 Key）**：只在启用管理功能时配置，供已授权的 DeerFlow 管理员上传、修改或删除内容，以及管理模型和检索参数。管理操作还须通过 DeerFlow 的权限检查、插件与连接的管理开关，以及 WeKnora 对此 Key 的授权。


## 验证

- `uv run --project backend --no-sync python scripts/check_extension.py /absolute/path/to/deerflow-extension-knowledge-suite` 校验项目、wheel 和已打包的 UI。
- 在已安装兼容 DeerFlow 宿主及本套件和开发依赖的 Python 环境运行 `pytest -q`。涉及重置 schema 的用例没有显式隔离配置时会跳过。
- 完整 PostgreSQL 集成测试：在本仓库运行 `uv build --wheel`，并准备 `postgres:16` 和兼容的本地 DeerFlow 测试镜像（需包含 `uv`、`pytest` 及 `/app/backend/.venv/bin/python`）。指定 `KNOWLEDGE_SUITE_TEST_IMAGE=your-test-image` 后，通过 `bash tests/run-isolated.sh /absolute/path/to/the.whl` 创建临时内部网络和独立数据库；该脚本不发布端口，也不接触现有实例。
- 浏览器模块测试：`node --test tests/browser/*.test.mjs`。

## 许可

[MIT](LICENSE)。本套件继承了 DeerFlow 扩展代码及其版权声明。