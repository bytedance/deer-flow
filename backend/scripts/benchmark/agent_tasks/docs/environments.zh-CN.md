# Agent Environment

环境是两组共享的实验条件。实验作者选择已审查的 Profile。任务用 `sandbox` 声明执行方式，用可选的 `requires` 列出所需能力。例如 [revenue-sql](../tasks/revenue-sql/task.yaml) 需要 `sandbox: docker` 和 `requires: [python.duckdb]`。Plan 在预检前拒绝执行方式不符、能力未知或能力不足的任务。

| 实验 profile | 任务 sandbox | 运行方式 |
| --- | --- | --- |
| `local-files-v1`（省略时默认） | `local` | LocalSandboxProvider，文件工具，无宿主机 Bash |
| `data-analysis-v1` | `docker` | 本机 AIO Docker，2 CPU、4 GiB，文件工具、Bash、Python、DuckDB 1.5.2 和 OpenPyXL 3.1.5 |
| `data-analysis-small-v1` | `docker` | 与上行共用镜像和能力，1 CPU、2 GiB |

```yaml
environment:
  profile: data-analysis-v1
```

两组共用相同的环境。实验 YAML 不能指定 Provider 类、挂载、镜像或容器前缀。一个实验内所有任务都必须匹配所选环境。Local 的 `network: none` 表示没有额外的容器网络资源，Gateway 所在进程仍可按运行模式访问模型服务。

## 新增环境

资源变体只需在 `environments/<名称>/profile.yaml` 写入完整配置，再由实验按名称选择。参见 [小规格环境](../environments/data-analysis-small-v1/profile.yaml) 和 [对应实验](../experiments/data-dictionary-sql-small.yaml)。名称须匹配 `^[a-z0-9][a-z0-9-]{0,62}$`。

注册表和新计划使用 `contract: 2`。Provider 决定 `sandbox`，能力列表去重后排序。离线读档无需注册表。缺少 `contract` 的环境按版本 1 校验原名称和能力顺序。

- `local` 只提供 `files`，使用 `network: none`。`aio-docker` 至少提供 `files` 和 `shell`，需要隔离网络、两个镜像及 CPU 和内存限制。
- 新增能力时，在 `core/environment.py` 登记名称和允许的 Provider，在 `runtime/environments/aio_docker.py` 加入对应探针并补充测试。已有 Python 能力包括 `python`、`python.duckdb`、`python.openpyxl` 和 `python.sqlite3`。带点的能力必须和它的上级一起声明，例如 `python.duckdb` 需要 `python`。
- 更换镜像时，提前构建或加载所需镜像，更新 Profile 的镜像引用、能力和可选的 `versions` 精确版本约束。SQLite 按 `sqlite3.sqlite_version` 核对。运行时不安装依赖。

## 复现 #9194

从 `backend/` 运行。使用本地 Unix socket 连接 Docker Engine 28 或以上版本，允许 Docker Desktop 共享归档所在目录。准备好两个 Git 提交 `56c5587d97642e2adecab7acf131454703cdf5c1` 和 `460ff9870b84d72bc22dcb0e7c239617b27a6444`。预装依赖不需要模型密钥。以下命令在准备镜像时需要访问镜像仓库和 PyPI。

```bash
env_dir=scripts/benchmark/agent_tasks/environments/data-analysis-v1
proxy=$(awk '$1 == "proxy_image:" {print $2}' "$env_dir/profile.yaml")
docker pull "$proxy"
docker build -t deerflow-bench-data-analysis:v1 "$env_dir"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks pipeline data-dictionary-sql --batch smoke --archive bench-9194.local/sql
```

如需断网构建，先缓存基础镜像和代理镜像。将 Dockerfile、requirements.lock 及与锁文件哈希匹配的 CPython 3.10 Linux wheel 一起放入单独的临时构建目录，再运行 `docker build --network none`。只有镜像构建阶段使用安装包。运行时使用预检解析的本地镜像 ID。

运行 `pipeline` 会追加设计、试验、评分、报告和阶段事件。打开归档中的 `index.md` 查看各阶段。报告按冻结记录列出资源限制、能力和固定版本，旧记录只显示已有信息。部分失败时保留原证据，后续步骤若被跳过，可在归档上单独追加 grade 和 report。重新执行需要新的设计 ID。

实验使用合成订单。脚本读取各自的 `SKILL.md`，执行挂载的 `scripts/analyze.py` 检查表结构，读取字典，写出 SQL 并由 DuckDB 导出 JSON。脚本在第一次 Shell 调用时独占创建临时目录，第二次要求能看到该目录和非空的表结构记录。校验两个文件的实际交付、查询模板和两笔净收入，分别为 192 元、144 元，合计 336 元。两组的工具调用和 SQL 由脚本指定，分数只说明运行路径和产物是否满足预期。脚本上报的 token 是模拟计数。

## 生命周期和证据

1. Plan 解析共享环境。AIO 先检查引擎和本地镜像，再用一个禁网临时容器检查所选能力及版本约束。计划冻结 Profile 和主镜像、代理镜像 ID。装配预览禁止申请试验实例。归档重放前重验 Profile 和镜像，离线评分不需要 Docker。
2. Run 为每次执行生成独立 Worker、Home、Thread 和随机 attempt ID。AIO 用它派生容器前缀和资源标签。父进程启动前写 `environment/attempt.json`，子进程在创建前写 `intent.json`，首次核验通过后写 `instance.json`。这些诊断文件不含代理令牌。Docker socket 仅供受信的宿主执行进程使用。不要使用不受信的 Harness 或插件。
3. AIO Provider 负责容器创建、网络、Shell、文件访问和正常回收。基准适配器拒绝外部发现和第二次创建。在返回客户端前核验镜像、主容器、代理、网络、完整挂载和资源限制。Skill 目录只读。workspace、uploads、outputs 使用当前 Trial 的独立可写目录。一次试验允许释放后重新获取同一实例。
4. 父进程在 Worker 退出后核对 Docker daemon、专属标签和完整物理 ID，检查并回收残留。发生补偿回收的 Trial 记为基础设施错误。归属或清理无法确认时标为 pending 并停止后续 Trial。若父进程本身也被强制结束，需根据创建记录核查残留，不要按通用名称前缀批量删除。
5. 评分只消费已封存的 `environment.json`。依据执行、任务、组别和重复序号检查回执归属，核对固定条件和清理状态。重复的实例或网络 ID 令相关试验退出有效比较。历史无环境字段的归档沿用旧规则。

新增环境优先复用已有 Adapter。新增后端时实现 `runtime/environments/base.py` 的预检、Worker 配置、绑定、核验与清理接口，注册受信的 Profile 和 Provider 适配，补充实际资源身份检查。AIO 专用实现使用 DeerFlow 的内部创建和建连方法，升级 Harness 时需重跑隔离测试。

## 验收

默认基准测试无需 Docker。下面的单项回归会在当前机器上真实创建四次试验，要求镜像已就绪且 Docker 能访问 pytest 的临时目录。

```bash
AGENT_TASKS_TEST_DOCKER=1 PYTHONPATH=. uv run pytest -q tests/test_bench_agent_tasks_run.py::test_data_dictionary_sql_in_isolated_docker
```
