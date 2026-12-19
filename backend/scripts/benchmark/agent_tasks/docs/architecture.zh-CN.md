# Agent Tasks v0.1 架构与职责

[运行指南](../../../../docs/AGENT_TASKS.md) · [实施范围与验收](./implementation-plan.zh-CN.md) · [Agent Environment](./environments.zh-CN.md) · [离线回归矩阵](./regression.zh-CN.md)

2026-12-19 更新。本文保留 2026-12-17 设计提案中的职责划分，描述当前实现。实验和任务的字段以 [spec.py](../core/spec.py) 为准，命令和预期结果见运行指南。

**目标**　让贡献者用一份实验定义和可复用任务验证一个改动。报告能回答两组实际加载了什么、是否触发、对任务和成本有什么影响、哪些样本退出了比较。CI 读取同一版结果，按项目策略决定是否放行。

## 1. 范围与判断标准

评测 Agent Harness 的产物、行为、可靠性和成本。固定 Gateway、评测器、依赖及运行权限。可为每个 Trial 单独创建 Gateway 实例，**Gateway 版本和行为都不作为实验变量**。需要修改 Gateway 才能成立的比较不纳入本系统。v0.1 采用单因素、双组、同任务同重复序号配对，交替先后顺序。

[压缩模板](../experiments/compaction-observation.yaml)用配置差异测试观察链路。[预算边界](../experiments/context-budget-boundary.yaml)和[系统提示稳定性](../experiments/system-prompt-stability.yaml)共用源码装配与请求观察能力。[Skill 正文](../experiments/data-dictionary-guidance.yaml)限制两组只能改变同一技能的正文。各案例的业务判据都留在任务中。

| 问题 | 所需证据 | 不足以支持结论的证据 |
|---|---|---|
| 设计者改变了什么 | 声明的干预和实际差异清单 | 分支名 |
| 两组加载了什么 | 共同宿主身份、分组实现身份、有效配置及装配回执 | 只有 HEAD 或补丁文件名 |
| 任务是否触及该逻辑 | 干预机会、调用位置及条件的独立观测 | 只有装配指纹 |
| 对任务有什么影响 | 可复核的产物、事件、评分和配对统计 | 脚本按预设执行完毕 |

例子见 [上游 #9191 差异](https://github.com/bytedance/deer-flow/pull/9191/files)。装配完全相同，边界比较仍可改变请求。反过来，现有 smoke 在无 MCP 工具时也能改变装配策略，却未触发实际工具延迟加载。两种事实必须同时容纳。

## 2. 四份稳定契约

```text
设计者  Subject + Intervention + Scenario + Evaluators + Design
                            │
Plan    校验输入 → 准备两组 → 解析证据需求 → 装配及比较 → 冻结
                            │
Run     每组独立进程 → 固定 Gateway + 对应 Harness + 同一观察器集
                            │
证据包  计划引用、装载回执、原生文件、扩展观察、完整性清单
                            │
Grade   离线核验计划与实际身份 → 归因 → 逐项评分及指标
                            │
Report  读取明确版本 → 配对、分母、差异和证据索引
```

| 契约 | 最少包含 | 所有者 |
|---|---|---|
| Experiment Definition | 被测基线、单一干预、任务及输入、评分规则、重复次数、预算、可选观察需求 | 设计者编写，Core 校验 |
| Execution Plan | 配对清单与顺序、每组冻结材料、差异白名单、试验模式、证据需求与实现版本、评分摘要、校验规则版本 | Plan 生成。Run 只执行通过校验的计划 |
| Evidence Bundle | 每次身份回执、原生事件与产物、扩展记录及清单、观测缺口、封存摘要 | Runtime 采集，父进程核验并封存 |
| Evaluation Result | 证据引用、核验结果、触达情况、判分器版本、逐项判定、诊断、成本和排除理由 | Grade 产生。Report 只读这些记录和封存证据 |

未显式声明的新能力默认关闭。旧数据走已有读取与校验路径，未知新版本给出清晰错误。不能因为历史数据缺少新字段就虚构身份或覆盖原记录。

## 3. 实验设计者的输入

配置对照用 `declared_lever` 和 `arms`。源码和 Skill 对照用 `intervention`。源码基线在 `subject.harness.revision` 中声明，允许填写完整提交号或 `HEAD`。后者在读取 YAML 时解析为当前检出的提交号，冻结后不再跟随分支移动。工作区的 Harness 源文件仍须与该版本一致。Skill 两组版本均须填写完整提交号。

以[预算边界实验](../experiments/context-budget-boundary.yaml)为例，两组共同固定日期，只有 control 恢复旧的边界条件。模型、工具和输入保持一致。三档窗口分别定义在三个任务中。

| 设计问题 | 作者提供的材料 | 负责校验的组件 |
| --- | --- | --- |
| 在哪里比较 | 当前检出、依赖、环境与可选的 `subject` | Plan 固定代码和装配身份，Run 核对实际加载回执 |
| 改了什么 | 配置路径与两组覆盖值，或一种 `intervention` | 干预规则校验实际差异与允许范围 |
| 触发条件是什么 | `tasks` 选择任务，任务中的 `turns`、初始文件和逐轮输入构成场景 | Runtime 按轮投料，检查用 `requires` 声明必要证据 |
| 怎样判定 | 任务中的 `checks`、`hidden/` 与可选的 `probe.py` | Grade 离线执行同一份规则。场景前提由 `precondition` 标识 |
| 如何配对 | `trials`、`model` 及预算 | Plan 冻结顺序，Report 只比较同任务、同次序的有效试验 |

探索性观察与必需证据分开声明。可选观察缺失要说明原因，不能补成一次有效的零值观测。

## 4. 三种干预共用一条流程

| 规则 | 配置干预 | 源码干预 | Skill 正文干预 |
|---|---|---|---|
| 变化 | 单个配置路径或上下文键 | 同一基线上的 Harness 补丁 | 同一公开技能的 SKILL.md 正文 |
| 固定 | 实现、宿主、输入和其他设置 | 宿主、依赖、配置、输入、观察器和评分 | 宿主、Harness、输入、配置、技能元数据和附属文件 |
| 组间有效性 | 声明路径确有差异，解析后装配也不同 | 实际源码树和目标模块摘要必须不同，装配指纹可以相同 | 装配只允许技能目录摘要变化 |
| 组内有效性 | 实际装配与本组该任务的计划一致 | 另核对实际加载路径、模块摘要和预装配回执 | 另核对冻结材料及观测到的激活版本 |

**实现边界**

- [interventions/](../core/interventions/) 按干预类别分目录。每个目录的 `rules.py` 声明版本化策略并校验归档，`intervention.py` 实现声明检查、两组准备、差异描述和执行前复核。只有 Plan 和执行前复核需要加载执行实现。
- [materials/](../core/materials/) 提供运行材料。预装配和正式运行都通过 `PreparedArm` 安装。归档中保留原有的 `subjects`、`previews` 和 `materials` 字段，`FrozenMaterials` 负责还原绑定和核对试验回执。Git 导出和树摘要在两种文件材料间复用。
- [comparison.py](../core/comparison.py) 负责生成比较记录、校验共同约束和判断能否配对。[注册表](../core/interventions/registry.py) 把每种干预的实现与支持的规则版本关联起来。离线读档只依赖纯规则和材料契约。

**Plan 冻结的比较规则**

新 Plan 的 `experiment.json` 使用 `comparison.version = 2`。以 [#9194](../experiments/data-dictionary-guidance.yaml) 为例，`comparison.policy` 包含以下字段。

```json
{
  "policy_version": 1,
  "distinct_assembly": true,
  "descriptor_paths": ["effective_policies.skill_catalog_hash"]
}
```

`policy_version` 标识该干预的规则版本。读档按类别和版本匹配本地可信校验函数，并逐字段比对策略。未知版本、字段缺失或擅自放宽条件都会被拒绝。归档不能指定可执行代码。两个装配指纹是否必须不同由 `distinct_assembly` 决定。`descriptor_paths` 是每个任务要求的完整差异列表，`null` 表示不限制，空列表表示要求零差异。实际变化的文件或设置仍记录在 `comparison.differences`。

早期无 `comparison` 的配置记录沿用原配对语义。第一版比较记录按原类别读取策略 1，旧配置记录仍在配对时排除同指纹。读取和复评不补写旧文件，不重算封印。历史数据可复评，执行旧 Plan 仍受代码和材料摘要约束。增加策略版本时保留原声明与原校验逻辑，按版本递增注册，新计划采用最后一版。

复用既有材料和证据接入新干预时，在 [spec.py](../core/spec.py) 增加输入声明，在该类别目录实现两份文件，在注册表登记一次并补全回归用例。公共比较、读档、评分和报告流程保持不变。新增材料格式、安装时机或回执时再扩展材料层。

**材料准备。** 初期只支持可信的本地源和固定依赖。在隔离目录中解析提交及补丁，验证路径、变更内容、应用结果和完整树摘要。限制在批准的 Harness 代码范围，不允许补丁更改 Gateway、评测器、评分、依赖、配置文件或逃出快照。拒绝空变化、越界路径、链接逃逸与缺失材料。启动前校验必要模块可解析，避免只记录 Git HEAD。

**运行身份。** 子进程第一次导入前选择对应的 Harness。预装配和执行必须采用相同启动描述。核对真正导入的包及目标模块来源，防范可编辑安装串组。不要强制提前导入懒加载模块来伪造触达。快照身份和实际模块加载记录分列，必要证明缺失时该结论不可验证。源码能力不自动执行陌生 PR，进程隔离和哈希不构成恶意代码沙箱。

**宿主身份与漂移原因。** 宿主身份只覆盖代码，分 Gateway、扩展 API 和 Runner 三部分记录。Runner 部分是 `cli/`、`core/`、`runtime/` 及顶层 `*.py`。代码目录中除字节码外的文件都计入，包括非 Python 文件和点文件，因为代码可能读取它们。编辑器或访达写入的文件（如 `.DS_Store`）同样计入，执行时报告 `code.host.runner drift`。`tasks/`、`experiments/`、`environments/`、`scripted/`、`docs/` 和顶层非 Python 文件不计入，它们分别由任务摘要与暂存副本、脚本摘要、定义摘要、材料摘要和冻结环境记录约束。因此加入一个计划不使用的文件，冻结的 Plan 仍可执行。未声明的顶层目录按代码计入，测试要求每个顶层目录都声明为代码或数据。源码比较的 `Identity.host` 仍是一个字符串，由三部分摘要合成。

执行前的拒绝只写入封闭集合中的原因：`definition`、`code.host.gateway`、`code.host.extension_api`、`code.host.runner`、`code.harness`、`code.dependencies`，以及冻结检查的 `definition or selection`、`environment`、`script`、`observer`、`turn schedule`、`task or evaluator`、`source`。事件的 `drift` 字段列出这些名称，`reason` 为 `<名称> drift`。旧版本写入的 Plan 事件只有一个宿主字符串，执行时报告 `code.host.runner drift`。其他异常只记录类名；校验错误另记字段路径和错误类型，路径中只保留基准自身模型声明的字段名和下标，映射键、未知键等其余部分记为 `*`，不记录值和异常文本。

检查顺序如下。执行时先比较定义摘要和代码各部分，再解析实验和任务，因此改动后无法解析、选择了不存在的任务或已被删除的定义报告 `definition drift`；所选任务无法加载报告 `task or evaluator drift`。随后改动或无法加载的环境配置报告 `environment drift`。接着逐个任务与计划比较，改动的任务报告 `turn schedule drift` 或 `task or evaluator drift`，早于读取任务的其他检查，也不会启动环境预检。

## 5. 证据驱动的观察能力

```text
Evaluator.requires + 设计者额外请求
         ↓
Plan 解析具体证据版本、作用域、必需性和提供者
         ├─ 现有 Runtime 直接提供
         └─ 批准的 Observer 经 extension-api 提供
         ↓
两组使用同一清单 → 收集、校验、封存 → 离线只读访问
```

| 证据语义 | 当前标识 | 来源或边界 |
|---|---|---|
| 交付和工具事件 | artifacts.v1、run_events.v1 | 现有 user-data、events 和 runs，优先复用 |
| 线程状态 | conversation_state.v1 | 现有 state，当前允许缺失，依赖它的检查应显式处理 |
| 模型调用输入 | model_requests.v1 | 使用 extension-api 的 MiddlewareContributor、MiddlewarePlacement 与 MODEL_PHYSICAL |
| 上下文压缩 | `context_compaction.v1` | 宿主事件、运行日志和线程状态互证。零次压缩需要独立确认 |

`context_budget.v1`、`tool_raw_results.v1` 和 `tool_visible_results.v1` 是早期提案里的候选接口。当前预算题使用 `model_requests.v1` 与校准材料。工具题用请求中的调用 ID 与线程状态核对成功回执。脚本观察器通过测试入口显式启用。

**解析规则。** 证据标识和主要版本决定兼容性。合并、去重、稳定排序。无提供者、多提供者未消歧、版本不兼容、调用者不覆盖、未授权能力等均在模型调用前处理。必需需求失败则拒绝。可选需求缺失写明原因。实际采集不完整按指标归因。一个扩展可提供多项证据，每个选中的实现只装载一次。清单列入计划、组内核验与复现材料。

**扩展边界。** 复用 `backend/packages/extension-api/deerflow_extension_api/{placement,contracts}.py` 与 Harness 现有扩展栈。MODEL_LOGICAL 包围一次逻辑决策，MODEL_PHYSICAL 观察经过请求变换的模型调用，宿主重试可再次经过。后者不能单独证明 SDK 序列化后的 HTTP 载荷、服务商内部重试、签名接受或内部裁剪前变量。SystemModelCallObserver 不是 lead 模型逐次请求的替代品。

- 由受控运行环境提供获准的观察器，两组锁定实现摘要、参数、作用域、顺序和挂载位置。保留 `RUNNER_OWNED` 对任意 plugins、extensions、宿主配置和外部工具的限制。实验 YAML 不能直接点名任意可执行类。
- 生产观察器应为独立扩展包，遵守仓库扩展流程。仓内可用测试夹具验证契约与真实装配。缺少真实提供者不能把模拟记录包装成已接通服务。只有现有挂载位置确实不足时才另议通用 Hook。
- 观察器只采集事实，不改写请求、不决定得分、不调用付费模型。原生证据足够时不加载。装配预览不得产生试验记录或额外模型调用。
- 记录 trial、run、轮次、调用者、逻辑调用与尝试序号、观察位置、消息角色与顺序、内容摘要、工具集合摘要和获准标记。用于 #9171 的 system 文本摘要排除每次生成的 ID，保留内容与块顺序。按需记录可独立检查的协议标记次数。不能只记录结论布尔值。
- #9191 用未裁剪的校准请求固定系统内容、工具定义、历史和当轮输入的计数及摘要。场景检查扣除输出预留、系统和工具开销。偏离预期档位的 trial 退出比较，实际保留了哪些消息由内容摘要另行判定。

## 6. 证据、判分与报告

下图列出可选文件。源码对照才有源码回执，观察记录按需求生成。原生数据包括 `trial.json`、`runs.json`、`events.jsonl`、`state.json`、日志、用户数据及其清单。

```text
trials/<task>/<arm>/<rep>/
├── subject.json
├── observations/
│   ├── manifest.json
│   ├── model_requests.v1.jsonl
│   └── context_compaction.v1.jsonl
└── seal.json
```

清单保存提供者、版本、来源、数量、状态和每文件摘要。校验器验证来源身份及文件集合，拒绝缺失、替换和越界引用。先脱敏、再生成最终摘要与封存。原始资料、凭据、请求全文和模型私有内容不能随仓库提交。默认只记录必要摘要。观察记录不进入模型可见工作区。

每次评分必须能追溯到不可变的证据、规则和判分器。Grade 不需要启动被测 Harness。报告引用明确的 Grade 版本，分列流程完成、对照有效性、触达、质量、可靠性和用量完整性。下列情况不得合并为相同的失败。

| 情况 | 呈现方式 |
|---|---|
| 可评分的完成或预算耗尽 | `behavior` 或 `budget`，按任务判据给出通过或失败 |
| 每次运行有一条终态事件、一张交付回执 | 重复、缺失或终态与运行记录不符时排除该对。回执明确交付列表为空时，交付判据正常判为失败 |
| 提供方重试期间超时，或执行条件不具备 | `blocked`，`passed=null`，排除整对 |
| 装配错位、证据损坏、未命中必要场景、判据异常 | `eval_error`，保留原因和其余有效配对 |
| 已经确认没有压缩 | 记录明确零值。观察缺失、无法完成核验和确认零次分别呈现 |
| 用量或缓存计数缺报 | 用量不完整排除该对的成本比较。缓存缺报显示未知并单列覆盖数，显式 0 仍可测 |
| 只修正评分或展示 | 基于相同运行追加 Grade 或 Report，保留旧版本 |

报告的 `trial_checks` 对应被接受的评分记录。任务用 `report_fields` 选出允许显示的数值和布尔值，报告保留配对资格、失败项与相对路径。[CI 策略](../../../../tests/support/agent_tasks_ci.py)检查候选版本、阶段、封存摘要和预期触发条件。流水线成功退出本身不能保证存在有效配对。CI 只输出经筛选的摘要，原始归档留在受信环境。

## 7. 代码组织与演进

沿用 `cli/`、`core/`、`runtime/`。CLI 表达用户选择，Core 管理契约、对照、依赖解析和离线评估，Runtime 负责装载与收集。核心不依赖具体观察器，观察器不依赖某道题，Evaluator 不连接 Gateway。既有 `core.__init__` 延迟导入边界继续有效。

| 新需求 | 首选变更位置 |
|---|---|
| 同类补丁或新任务 | 实验材料、声明和任务验收测试 |
| 在已有证据上新增指标 | 离线规则或 probe |
| 需要新事实 | 观察器、证据版本和兼容性测试 |
| 需要新输入时机 | 受控场景动作、回执和隔离测试 |
| 实施自变量方式改变 | 干预准备器及其校验策略 |

当前范围之外包括多组统计、自动调度服务、跨版本 Gateway 和任意可执行场景脚本。是否调用真实模型、是否触发部署和阈值选择由调用方决定。
