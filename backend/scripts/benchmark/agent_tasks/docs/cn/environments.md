# 执行环境

[总览与目录](../../README.md) · [English](../en/environments.md)

环境是两组共享的实验条件。实验作者选择已审查的 Profile。任务用 `sandbox` 声明执行方式，用可选的 `requires` 列出所需能力。例如 [revenue-sql](../../tasks/revenue-sql/task.yaml) 需要 `sandbox: docker` 和 `requires: [python.duckdb, python.openpyxl]`。Plan 在预检前拒绝执行方式不符、能力未知或能力不足的任务。

| 实验 profile | 任务 sandbox | 运行方式 |
| --- | --- | --- |
| [local-files-v1](../../environments/local-files-v1/profile.yaml)（默认） | `local` | LocalSandboxProvider，文件工具，无宿主机 Bash |
| [data-analysis-v1](../../environments/data-analysis-v1/profile.yaml) | `docker` | 本机 AIO Docker，2 CPU、4 GiB，文件工具、Bash、Python、DuckDB 1.5.2 和 OpenPyXL 3.1.5 |
| [data-analysis-small-v1](../../environments/data-analysis-small-v1/profile.yaml) | `docker` | 与上行共用镜像和能力，1 CPU、2 GiB |

```yaml
environment:
  profile: data-analysis-v1
```

两组共用相同的环境。实验 YAML 不能指定 Provider 类、挂载、镜像或容器前缀。一个实验内所有任务都必须匹配所选环境。Local 的 `network: none` 表示没有额外的容器网络资源，Gateway 所在进程仍可按运行模式访问模型服务。

## 运行 SQL 样例

在 `backend/` [准备环境](quick-start.md)，核对 [#9194](../../experiments/data-dictionary-guidance.yaml) 的两个技能提交。首次准备可能需要获取对应 Git 历史，执行和重评不会自动下载代码。

```sh
git cat-file -e '56c5587d97642e2adecab7acf131454703cdf5c1^{commit}'
git cat-file -e '460ff9870b84d72bc22dcb0e7c239617b27a6444^{commit}'
```

[指导语实验](skills.md) 只走文件工具，核验交付与答案。两个 SQL 实验还实际执行挂载的 Skill 脚本，分别验证标准和小规格环境下的隔离与交付。每个实验内部固定资源，只改变 Skill 正文。三次实验各有 2 对，脚本预期两组均通过 2 次。不能把两个独立实验间的耗时差解释成 Skill 的效果。

### 首次准备镜像

使用 Docker Engine 28 或以上版本的本地 Unix socket，并允许 Docker Desktop 共享临时目录。已有镜像时可直接执行下一段的检查。缺少镜像时，以下命令会访问镜像仓库和 PyPI。

```sh
env_dir=scripts/benchmark/agent_tasks/environments/data-analysis-v1
proxy=$(awk '$1 == "proxy_image:" {print $2}' "$env_dir/profile.yaml")
docker pull "$proxy"
docker build -t deerflow-bench-data-analysis:v1 "$env_dir"
```

如需断网构建，先缓存基础镜像和代理镜像。将 Dockerfile、requirements.lock 及与锁文件哈希匹配的 CPython 3.10 Linux wheel 一起放入单独的临时构建目录，再运行 `docker build --network none`。只有镜像构建阶段使用安装包。运行时使用预检解析的本地镜像 ID。

### 离线执行

先确认两个本地镜像可用。执行预检还会核对模块版本和实际能力，缺失时先修复环境。已安装 Python 依赖、预置镜像和 Git 对象的机器无需模型密钥。

```sh
env_dir=scripts/benchmark/agent_tasks/environments/data-analysis-v1
proxy=$(awk '$1 == "proxy_image:" {print $2}' "$env_dir/profile.yaml")
docker version --format '{{.Server.Version}}'
docker image inspect --format '{{.Id}}' deerflow-bench-data-analysis:v1 "$proxy"
SQL_ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline data-dictionary-sql --batch smoke --archive "$SQL_ARCHIVE"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline data-dictionary-sql-small --batch smoke --archive "$SQL_ARCHIVE"
```

运行 `pipeline` 会追加设计、试验、评分、报告和阶段事件。打开`$SQL_ARCHIVE/index.md` 查看各阶段。报告按冻结记录列出资源限制、能力和固定版本，旧记录只显示已有信息。部分失败时保留原证据，后续步骤若被跳过，可在归档上单独追加 grade 和 report。重新执行需要新的设计 ID。

实验使用合成订单。[脚本](../../scripted/revenue-sql.yaml)读取各自的 `SKILL.md`，执行挂载的 `scripts/analyze.py` 检查表结构，读取字典，写出 SQL 并由 DuckDB 导出 JSON。脚本在第一次 Shell 调用时独占创建临时目录，第二次要求能看到该目录和非空的表结构记录。校验两个文件的实际交付、查询模板和两笔净收入，分别为 192 元、144 元，合计 336 元。[评分](../../tasks/revenue-sql/probe.py)时只比对模板与导出的行，接受除数 `100`、`100.0` 和 `100.00`，不会在宿主执行提交的 SQL。错误列、过滤条件或金额应判失败。两组的工具调用和 SQL 由脚本指定，分数只说明执行路径和产物是否满足预期。脚本上报的 token 是模拟计数。

**判读环境问题**　缺少 Git 对象、无法连接 Docker 或缺少镜像可能在 Plan 就停止。若已产生试验，检查对应的 `environment.json`，核对 `isolation_verified`、`cleanup.status` 和 `cleanup.recovered`。清理失败或使用错误环境的试验不能计入正常比较，保留归档诊断后再开始新设计。

## 新增环境

资源变体只需在 `environments/<名称>/profile.yaml` 写入完整配置，再由实验按名称选择。参见 [小规格环境](../../environments/data-analysis-small-v1/profile.yaml) 和 [对应实验](../../experiments/data-dictionary-sql-small.yaml)。名称须匹配 `^[a-z0-9][a-z0-9-]{0,62}$`。

注册表和新计划使用 `contract: 2`。Provider 决定 `sandbox`，能力列表去重后排序。离线读档无需注册表。缺少 `contract` 的环境按版本 1 校验原名称和能力顺序。

- `local` 只提供 `files`，使用 `network: none`。`aio-docker` 至少提供 `files` 和 `shell`，需要隔离网络、两个镜像及 CPU 和内存限制。
- 在 AIO 镜像内预装依赖。复制小规格 Profile，改名后按需替换下面两项。任务只在 `requires` 里填写实际需要的能力。任务无法触发任意导入。

```yaml
capabilities: [files, shell, python, python.duckdb, python.openpyxl, python.PIL, python.et_xmlfile]
versions: {python.duckdb: "1.5.2", python.openpyxl: "3.1.5", python.et_xmlfile: "2.0.0"}
```

`python.<模块名>` 使用区分大小写的公开顶层导入名，必须同时声明 `python`。模块名以英文字母开头，后面只接受英文字母、数字或下划线，最长 128 个字符，排除 Python 关键字。普通依赖只需修改 Profile。新增其他检测方式或功能性检查才需要扩展探针。

预检在禁网、受 CPU 和内存限制的临时容器里调用镜像的 `python`。固定程序按声明导入，名称与版本作为数据传入。导入会执行包的初始化代码，请使用受信的镜像和 Profile。运行时不会安装依赖。只有 Profile 可以指定导入项，宿主和离线评分不会为检查依赖导入这些模块。

- 省略版本时，普通模块能导入即可。指定版本时，普通模块需要 Python 3.10+ 提供的发行包元数据。比如 `python.PIL` 会检查 Pillow 的版本。没有对应发行包、多个发行包共同提供模块或版本不精确匹配时均拒绝。
- `python` 核对解释器版本。DuckDB、OpenPyXL 和 SQLite 保留实际查询或新建工作簿的检查，SQLite 核对 `sqlite3.sqlite_version`。
- 重放先核对两个镜像 ID，再执行探针。预检超时会按独立标签查找并回收容器。探针只验证依赖和基础命令。首次登记镜像时仍需跑一次完整的 AIO 任务，确认服务启动、工具及挂载都能工作。

## 生命周期和证据

1. Plan 解析共享环境。AIO 先检查引擎和本地镜像，再用一个禁网临时容器检查所选能力及版本约束。计划冻结 Profile 和主镜像、代理镜像 ID。装配预览禁止申请试验实例。归档重放前重验 Profile 和镜像，离线评分不需要 Docker。
2. Run 为每次执行生成独立 Worker、Home、Thread 和随机 attempt ID。AIO 用它派生容器前缀和资源标签。父进程启动前写 `environment/attempt.json`，子进程在创建前写 `intent.json`，首次核验通过后写 `instance.json`。这些诊断文件不含代理令牌。Docker socket 仅供受信的宿主执行进程使用。不要使用不受信的 Harness 或插件。
3. AIO Provider 负责容器创建、网络、Shell、文件访问和正常回收。基准适配器拒绝外部发现和第二次创建。在返回客户端前核验镜像、主容器、代理、网络、完整挂载和资源限制。Skill 目录只读。workspace、uploads、outputs 使用当前 Trial 的独立可写目录。一次试验允许释放后重新获取同一实例。
4. 父进程在 Worker 退出后核对 Docker daemon、专属标签和完整物理 ID，检查并回收残留。发生补偿回收的 Trial 记为基础设施错误。归属或清理无法确认时标为 pending 并停止后续 Trial。若父进程本身也被强制结束，需根据创建记录核查残留，不要按通用名称前缀批量删除。
5. 评分只消费已封存的 `environment.json`。依据执行、任务、组别和重复序号检查回执归属，核对固定条件和清理状态。重复的实例或网络 ID 令相关试验退出有效比较。历史无环境字段的归档沿用旧规则。

新增环境优先复用已有 Adapter。新增后端时实现 [运行时契约](../../runtime/environments/base.py) 的预检、Worker 配置、绑定、核验与清理接口，注册受信的 Profile 和 Provider 适配，补充实际资源身份检查。AIO 专用实现使用 DeerFlow 的内部创建和建连方法，升级 Harness 时需重跑隔离测试。

## 验收

默认基准测试无需 Docker。下面的单项回归会在当前机器上真实创建四次试验，要求镜像已就绪且 Docker 能访问 pytest 的临时目录。

```sh
AGENT_TASKS_TEST_DOCKER=1 PYTHONPATH=. uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py::test_data_dictionary_sql_in_isolated_docker
```

---

[公共技能](skills.md) · [归档与重评](archive.md) · [排错与隐私](operations.md)
