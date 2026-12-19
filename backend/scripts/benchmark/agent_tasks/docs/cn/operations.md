# 排错与隐私

[总览与目录](../../README.md) · [English](../en/operations.md)

保留私有原始归档。从失败阶段、对应事件和受影响的任务、组别、重复序号开始查起。复现使用新输出目录，以便保留原始证据。

## 再跑之前

在 `backend/` 先核对检出、工具版本和原生预览。排查目标实验时换成对应的名字或 YAML 路径。依赖测试观测的设计要用[批准的入口](evidence.md)。普通 Plan 不带 `--out` 即可查看诊断，不会创建输出目录。

```sh
git rev-parse HEAD
git status --short
uv --version
uv run --offline python --version
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks plan smoke
```

| 现象 | 处理方式 |
| --- | --- |
| 归档事件只有异常类别 | 单独预览，查 YAML 行号或校验路径及错误类型。未知键会隐藏成 `*`，只有声明为列表的索引才显示序号 |
| `no_provider` 或 `scope_not_covered` | 核对证据 ID、主版本、调用方范围和入口。可选来源缺失时会保留原因 |
| 两组装配相同 | 比较生效值和路径。声明的配置变量必须影响装配。源码补丁遵循不同的[规则](arch.md) |
| `missing capability` | 在 Docker 预检前核对任务 `sandbox`、`requires` 与共享环境 |
| `environment preflight failed` | 检查本地 Docker 服务、固定镜像和[环境探针](environments.md) |
| `environment probe cleanup unconfirmed` | 即使没有试验启动也可能残留预检容器，先核验归属 |
| `environment cleanup unconfirmed` | 检查本次试验的 attempt、intent 和 instance 记录。清理资源前核对服务、标签和完整物理 ID |
| 所有阶段完成却没有有效配对 | 查看 `unexpected_rows`、`paired.excluded_pairs`、各题各组标记、场景前提和封存状态，参照[判分规则](grading.md) |
| `seal_broken` 或 `stale_grade` | 对照原计划、试验、封存和评分引用。恢复可信副本或重新执行，保留损坏副本用于排查 |

### macOS 产生意外的临时文件

如果宿主隔离测试在应为空的临时目录中只发现了 `xcrun_db`，检查实际调用的是哪一个 Git 入口。Apple 的 `/usr/bin/git` 可能在查询提交时创建该缓存。可在当前测试 Shell 中直接使用已安装的开发工具，再运行同一测试。保留原有断言。

```sh
export PATH="$(dirname "$(xcrun --find git)"):$PATH"
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k scripted_experiment_runs
```

## 冻结设计为何拒绝执行

Run 事件中可能包含 `drift` 列表。[归档读取逻辑](../../core/archive.py)在**解析前**比对定义文件内容和代码。因此即使修改后的定义无法解析，也可能先报告漂移。选定任务是否可读取、环境、轮次和任务摘要等会在执行对应材料前检查。

| `drift` 条目 | 先核查什么 |
| --- | --- |
| `definition` 或 `definition or selection` | 原始实验定义文件及选择的任务 |
| `code.host.gateway`、`code.host.extension_api` | Gateway 或扩展 API 树是否变化 |
| `code.host.runner` | 执行器代码目录、顶层 Python 文件及旧计划是否缺少宿主分项 |
| `code.harness`、`code.dependencies` | Harness 源码、解释器、已安装包的版本和依赖锁文件 |
| `environment` | 所选环境定义、镜像和能力 |
| `script`、`observer` | 脚本文件、观察器实现与绑定 |
| `turn schedule`、`task or evaluator` | 轮次与上传安排、题目、判据或暂存副本 |
| `source` | 原始补丁、提交和各组源码或材料快照 |

[执行器身份](../../core/materials/harness.py)覆盖顶层 Python 文件，以及 `cli/`、`core/` 和 `runtime/` 目录中的**所有非字节码文件**。这包括其下的 `AGENTS.md` 和 `.DS_Store` 等意外生成的文件。未声明的顶层包视为代码。顶层 README、顶层开发指引和 `docs/` 不参与这部分摘要。选中的任务、实验、脚本和环境有独立绑定。

**更新检出后**，如果代码目录中的指引变化，应重新冻结设计。加入这些文件之前冻结但尚未执行的计划会被拒绝。确实需要执行原计划时请使用原来的检出和环境。已完成的证据仍可经常规校验后[重评](archive.md)。旧证据保持原样。

## 保护凭据与输出

- 使用可信的实验、判据、补丁、观察器和模型类。Worker 以本地权限导入 Python。摘要能揭示漂移，不能让任意代码变得安全。
- 使用 `$OPENAI_API_KEY` 这类占满整个值的环境变量引用。[配置检查](../../core/config.py)拒绝凭据字段下的字面值（包括数字和布尔值）、请求头字面值、内联 Bearer 值及含用户信息的 URL。把**完整请求头值或 URL** 放入变量。`max_tokens` 等计数可以是数字。`AGENT_TASKS_*` 保留给执行器控制变量。
- 引用值短于八个字符时可能误改无关文本，会被拒绝。暂存任务、脚本和所选技能材料中出现引用值也会阻止计划。不要把密钥写入这些材料。
- 各 Worker 仅继承允许的路径、语言环境、代理等变量以及需要的配置引用，拥有独立 Home 和临时目录。作业中避免注入追踪密钥、部署开关和无关凭据。
- 执行器在保留输出和计算指纹前替换文本和 JSON 转义文本中的引用值，也处理代理凭据和被引用 URL 中的用户信息。含匹配密钥的非文本文件可能被删除，文件名记录在 `gateway.log`。检查 `redacted_files`。已交付用户数据被改写会使评测无效。Base64 等其他编码可能逃过脱敏。
- 普通 `plan --out` 和 `run --out` 用 `.agent-tasks-owner` 独占全新或空目录。相对路径从调用目录算起。请在 Git 之外使用私有临时路径。即使经过过滤，输出也可能含提示、模型回复、上传文件、日志和本机路径。

## 了解执行限制

- 核对每题实际使用的模型、供应商预算和凭据后才能启用 `--live`。混合计划可能付费。批次名、依赖离线解析和模型调用开关都不能阻止工具访问网络。token 阈值在执行后检查，系统没有费用上限。
- 默认环境提供文件工具。扩展、MCP、存储和工具集合受执行器控制。`interaction: autonomous` 和人工工具审批会被拒绝。子 Agent 用量统计不足以证明委派成功。系统提示还可能在跨日时变化，[预算补丁](middleware.md)会固定日期。
- 在 Python 默认中断处理器下，Ctrl-C 在 POSIX 结束当前进程组，在 Windows 仅结束试验进程。已结束的 Worker 保留结果。中断的 Worker 可能留下 `Interrupted` 类型的 Harness 记录。即使再次中断，父进程也会在完成脱敏和封存后以 130 退出。后续试验可能没有记录，参照[批次恢复](archive.md)。
- 修改模型错误处理或会话数据后运行 `make test-benchmark`。装配描述变化可能导致 Plan 失败，会话身份变化可能显示为 `state_unverified`。回退标记消失可能让供应商错误被静默计成失败尝试。重试等待的判断还依赖可能变化的 Gateway 警告文案。

---

[归档与重评](archive.md) · [判分规则](grading.md) · [执行环境](environments.md)
