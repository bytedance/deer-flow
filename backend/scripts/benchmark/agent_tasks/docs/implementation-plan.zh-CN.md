# Agent Tasks 分阶段改造与验收计划

[架构设计 v2](./architecture.zh-CN.md)

2026-12-17 · 未实施的工程计划 · 基线 `09c7064ba`

## 交付范围

第一轮目标是贯通「配置对照兼容 → Harness 源码对照 → 声明式证据 → #9191 → #9171」。在此基础上完善实验归档和按轮投料。Gateway 仅作固定宿主。全程先用离线、合成、可复核的输入。任何真实模型实验单独选择和计费，不能随离线验收自动启动。

本文中短路径以 `backend/scripts/benchmark/agent_tasks/` 为根。测试位于 `backend/tests/`。阶段验收是将来要达到的标准，本文不声称测试已经运行。

| 阶段 | 交付 | 依赖 | 通过后允许做什么 |
|---|---|---|---|
| S0 | 原行为基线、回归矩阵、接口样例 | 文档版本确定 | 并行开始 A、B |
| S1 · A | 集中对照有效性规则，保留配置模式 | S0 | 接入第二种干预 |
| S2 · A | 可核验的每组 Harness 快照和启动 | S1 | 相同装配下运行代码对照 |
| S3 · B | 证据依赖解析、Observer、只读视图 | S0 可独立开发，接线依赖 S2 | 合并两条开发线 |
| S4 | #9191 边界用例及反例 | S2 + S3 | 证明源码对照能测到请求变化 |
| S5 | #9171 独立接入 | S4 验收 | 衡量第二个案例的接入成本 |
| S6 | 冻结计划、批次和无覆盖重判 | S5 | 端到端归档验收 |
| S7 | 分轮材料及工作区快照 | S6 | 复验 #3912 持续编辑场景 |

## 共同要求

1. 每阶段用独立提交，附实际修改文件、命令、退出码、失败记录、未验证项和证据路径。不得清理上一阶段的失败、旧计划、原评分和原报告。遇到设计变化先保存旧版，再记录原因及差异。原始运行资料保存在仓库外。
2. 先读目标仓各级 AGENTS.md。复用 `test_bench_agent_tasks.py`（契约）、`test_bench_agent_tasks_run.py`（计划和真实 Gateway 执行）、`test_bench_agent_tasks_grade.py`（判分及报告）。实现只触及必要模块，旧命令、公开导入及 JSON/退出码有兼容性测试。不得将凭据、运行资料、个人路径、宿主环境或单独的生产扩展包加入本仓。
3. 各阶段先运行对应小套件，集成点执行下方完整验证。依据 backend 指引在动手前后运行离线后端套件，记录基线已有失败。若环境缺依赖或执行未完成，保留准确原因与实际覆盖范围，禁止把阻断写成通过。
4. 不能依靠工作区的未提交资产。该提交只有三个基础题和 smoke。#3912 的原试跑素材未随本分支发布，使用独立合成的小夹具或现有测试构造器复现必要语义。

### S0　基线和契约样例

**改动。** 先记录干净的提交、Python 和依赖版本。审查 `core/{spec,bundle,synthetic,run,report}.py` 及现有三套测试。保存一次旧版 smoke 的 plan、run、grade、report 和各步日志。只补欠缺的测试，优先保留原有 golden 输出。冻结一份原格式样例供之后离线读取，不能依赖新版本重新生成「旧数据」。

**验收。**

- [ ] 不连接任何模型供应商。真实 Gateway + scripted 走通现有五条命令。区分脚本完成、评分通过和有效配对数。
- [ ] 校验错误配置、相同装配拒绝、组内指纹漂移、证据篡改、异判分器、缺配对、缺用量和旧目录读取。保留一张测试名与覆盖行为对照表。
- [ ] A、B 确认以下接口样例。共同标识为 execution、task、arm、rep，事件追加 run、turn、caller、attempt。身份不使用工具调用 ID 单独充当主键。

### S1　将比较规则从各阶段提取出来

**改动。** A 核对 `core/spec.py` 的 ArmSpec、ExperimentSpec 和 `core/plan.py` 的 check_lever、plan_claimed。把旧配置契约规范化进同一比较规则。集中处理 `core/run.py::_refuse_identical_pairs` 与 `core/report.py::_build_paired` 中重复的组间判断。保留 `runtime/assembly.py::assembly_verdict` 和 `core/grade.py` 的组内校验。明确比较规则版本、失效原因与配对计划，兼容无版本旧单据。不要仅删除旧拒绝条件。

**验收。**

- [ ] 旧 YAML 及 smoke 语义保持。相同补丁、越界变化、变量别名解析后相同、装配无变化仍拒绝。错误信息保持脱敏。
- [ ] 用最小合成 #3912 场景，核对现有文件未读先改、回读后修改、正常终稿。独立记录拦截和最终结果。两组均提交正确终稿也可以有不同的拦截次数。
- [ ] 对同一份事实，Plan、Run 和离线判定遵守同一组间规则。缺少本组计划、错组和封存不匹配不能悄悄进入主统计。旧档案无需补字段。

### S2　加载和验证逐组源码

**改动。** A 建立受控的材料准备和比较策略。更新 `core/{spec,plan,config,bundle,run}.py`、`runtime/{worker,assembly,process,trial}.py`。用冻结的共同基线和不同补丁生成组材料，实际用到的路径、内容、补丁及来源分别有摘要。预装配和执行在首次导入前走同一启动逻辑。Gateway、评测器和 extension-api 的模块来源保持固定。保留原隔离、超时、凭据和子进程清理逻辑。把 `subject.json` 纳入证据封存，判分端只读。

**验收。**

- [ ] 在相同配置、相同组装指纹下，两份实现确有差异时可以执行。切换 AB/BA 顺序结果一致。模拟两边都从相同 editable 安装导入时必须发现错载。
- [ ] 无实际实现差异、工作树在计划后漂移、补丁逃逸、修改 Gateway、修改判分器、依赖漂移和执行时导入错误均有独立反例。拒绝原因可追溯，失败目录保留。
- [ ] 延迟导入未发生单独标记，防止「快照不同」冒充「改动生效」。组内装配漂移仍拒绝。老配置模式不能借代码模式绕过锁定项。
- [ ] 静态检查并对比两组实际导入来源。只调整当前工作目录或只记录 git_head 不足以验收。

### S3　声明式证据与 Observer

**可与 S1、S2 并行。** B 首先实现独立的 `core/evidence/` 及 `runtime/collector.py` 等小模块和契约测试。B 负责提出接线点，A 在集成时负责共享文件。最小交接如下。

| 接口语义 | 输入 | 输出或拒绝条件 |
|---|---|---|
| 解析需求 | required、optional、可用原生能力、获准扩展描述 | 稳定排序的提供者及版本清单。必需缺失、歧义或作用域不符应在预装配前失败 |
| 收集回执 | Trial 身份、调用者、时机、已脱敏事实 | 明确关联的观察记录和完整性状态。单次或重复注册可识别 |
| 构造封存清单 | 专属观察目录与身份 | 记录文件清单、版本、摘要、数量和完整性。A 将清单加入现有 seal，并在验证时核对所有成员 |
| 离线读取 | 已校验清单、证据类型和版本 | 授权的只读记录或明确缺失原因。缺失不当作 false 或 0 |

**接线。** `core/plan.py` 解析需求，`core/config.py` 只允许经评测器批准的提供者。保持 `plugins`、`extensions` 的用户覆盖禁令。通过现有 `MiddlewareContributor` 和 `Placement.MODEL_PHYSICAL` 做最小观察能力验证。测试夹具放到已有测试范围，生产包按独立扩展流程处理。不能修改被测代码冒充观察器。纯离线测试不得产生额外供应商调用。

A 接入 `core/bundle.py::seal_trial/verify_seal`，`core/checks.py` 的 ProbeContext 及 `core/grade.py` 的读取路径。B 提供 observer 数据和验收测试。观察器不读取答案、不控制分数。保留既有 probe 对事件和文件的访问。先确认现有挂载点能证明什么，再决定预算采集方式。

**验收。**

- [ ] 只需 run_events 的题零额外 Observer。两个 Evaluator 同时需要 model_requests 时只装载一次。两组提供者版本、位置和参数完全一致。
- [ ] 缺少必需提供者、冲突或版本不符时，未发起模型请求。可选项缺失仅标示不可观测。计划预览不产生 Trial 记录。
- [ ] 覆盖首次调用、重试、两轮、调用者区分、序号关联、未采集、脱敏、被篡改和丢失文件。观测开关不改变同场景的工具参数、模型输入和交付物。
- [ ] 在现有放置保证测试基础上，验证模型调用边界与重试层次。离线 Grade 可读取证据且不重启被测运行时。测试替身通过不等于独立扩展已交付。

### S4　首个源码实验 #9191

**改动。** [PR #9191](https://github.com/bytedance/deer-flow/pull/9191/files) 的运行时代码只改 `agents/middlewares/context_window.py`。基线与父提交 `192f741ff` 中该文件对象一致。对照组保持基线，实验组仅应用 `5d3b3de8e` 的 Harness 差异。不要改工作区的生产源文件来切组。B 准备任务、材料与判分，A 负责打通执行。使用合成历史和当前请求标记。对照 `test_context_budget_middleware.py` 的上游回归断言。

**重要细节。** 原脚本通过 `runtime/scripted_model.py::next_position` 从对话历史定位步骤。被测修复可能删除上一轮消息 ID。新用例须独立记录脚本进度并区分重试与新步骤，保留旧脚本兼容。模型窗口先扣输出预留，再按实际实现扣外层 system 的占用，不能重复扣减。B 表示裁剪函数口径的受保护量。校准后冻结输入，两组使用同一目标。旧历史要大于 1 token。

| 条件 | 预先登记的判据 |
|---|---|
| 目标 B−1 | 无法保留当前请求并压入预算。保持既定回退行为，不能强制删当前内容 |
| 目标 B | 修复后只保留所需内容。对照组应显示旧历史未裁剪问题 |
| 目标 B+1 | 两侧正常裁剪，无额外受保护内容损失 |

**验收。**

- [ ] 每档各一对，计划 6 个 Trial。逐次保存校准、裁剪条件、实际请求、原始状态和各条检查。固定模型脚本，不把估算 Token 写成真实费用。
- [ ] 当前消息和 system 内容保留，旧历史只在请求视图中裁剪，原状态未被改写。实测未达到相等条件时标注场景未建立，禁止凑出预期结果。
- [ ] 交叉加载、删除观察回执、改变一组未声明配置各有失败示例。若端到端不能稳定证明目标边界，报告组件测试与组合试验各自结论，保留差距。

### S5　独立接入 #9171，验证扩展成本

**改动。** [PR #9171](https://github.com/bytedance/deer-flow/pull/9171/files) 已在基线。处理 `71d6e30ca` 中 `tool_error_handling_middleware.py` 和 `durable_context_middleware.py` 的相关差异。对照组使用经核验的反向材料，实验组保留已修复基线。只增加实验定义、任务与受控 fixture、断言、测试及说明。用提交差异统计新增的通用阶段改动。

**验收。**

- [ ] 绑定工具后两次调用的 system 有序内容摘要相同。覆盖首次普通工具结果、首次产生持久化内容、重试无重复协议、无工具且无持久化内容时保持原状。
- [ ] 验证工具确被调用、结果可见及持久化字段确实首次出现。仅比较两个空哈希不得通过。对无法强制构造的路径保留独立组件回归及未覆盖标记。
- [ ] 复用 S4 的源码加载和请求观察，不增加按 #9171 特判的 CLI、调度、判分或报告分支。若缺通用字段，记录接口缺口，回到 S3 单独变更并回归 S4。离线结果不证明真实供应商签名已获接受。

### S6　归档和重判

**改动。** 在 `cli/{parser,commands,presentation}` 和 `core/{plan,run,grade,report,bundle}` 复用现有命令。新增可选全流程入口和从冻结计划执行的路径。保留旧命令行为。新归档分别命名设计版本、执行批次、评分及报告版本，建立单一索引。新版本重判必须显式指向旧 Run，不能覆盖前一份结果。

**验收。**

- [ ] validate 失败、Plan 失败、中断、部分完成、完整运行都有命令、时间、退出码、stdout、stderr、失败与未执行原因。脱敏后保存，任何阶段都不覆盖既有记录。
- [ ] 一个已确认计划对应一次执行。输入或代码漂移不得暗中重建计划。smoke、pilot、formal 分开启动，真实调用仍显式授权，预试不进入正式统计。
- [ ] 一次 Run 可追加两份 Grade 和 Report。确认执行证据摘要未变、没有新增模型调用、索引准确指向采用版本。旧平铺目录仍可读取。
- [ ] 归档区分设计输入、系统原生产物、额外分析与研究结论。首页逐批链接计划、证据、评分、报告、成本完整性和失败原因。

### S7　分轮场景与 #3912 复验

**改动。** 在 `core/spec.py` 保留字符串 turns 并支持结构化轮次，扩展输入摘要和 staging。`runtime/gateway.py::run_turns` 在每轮开始前投放声明的文件，结束且终止事件已确认后保存声明路径的快照。`runtime/trial.py` 接入收集和封存。保留默认一次性 seed 行为。仅允许相对路径及隔离区域，隐藏答案不得进入 Trial 可见区。

**验收。**

- [ ] 使用两轮合成输入证明首轮看不到第二轮文件，确认上传实际内容、可见清单、每轮工作稿和终稿的关系。
- [ ] 用六轮持续编辑场景覆盖预期每轮投放、修订及末轮交付。异常提前终止时不可投放未来材料。缺失快照、上传失败、路径逃逸和清单篡改都有明确诊断。
- [ ] #3912 的拦截、回读、重试参数和最终重复分别报告。无需复制 runtime 或依赖私有新闻正文。真实素材和付费模型验证需另行安排。

## 集成与复核办法

A 是唯一集成者，负责现有共享文件，包括 spec、plan、run、bundle、grade、checks、report、配置、启动和 CLI。B 负责新增证据实现、采集接口、脚本进度、离线观察夹具、任务和判分材料。两边可以在各自隔离分支补现有测试，但按测试函数分组，集成时保留双方用例。B 先交纯接口和伪造证据样例，再交真实挂载与场景。A 用提交引用集成，记录每次交接的基线、文件范围、命令、结果和剩余问题。共同文件先约定所有权，不直接覆盖另一条线。

从 `backend/` 运行。下列为当前已有命令，新增开关应在相应阶段落地后补入实际记录。

```bash
make test
make test-blocking-io
uv run python -m pytest -q tests/test_bench_agent_tasks.py tests/test_bench_agent_tasks_run.py tests/test_bench_agent_tasks_grade.py
uv run python -m pytest -q tests/test_extension_placement_guarantees.py tests/test_extension_stack_wiring.py
uv run python -m pytest -q tests/test_context_budget_middleware.py tests/test_tool_result_model_view.py tests/test_durable_context_middleware.py
make test-benchmark
```

旧版 smoke 取证示例。将命令行、退出码和标准流按阶段分别归档，预览与执行在旧实现中各自生成计划。新目录取唯一名称。

```bash
OUT=$(mktemp -d)
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks validate-tasks
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks plan smoke --out "$OUT/plan"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks run smoke --out "$OUT/run"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks grade "$OUT/run"
PYTHONPATH=. uv run python -m scripts.benchmark.agent_tasks report "$OUT/run"
```

每个里程碑需交付提交或补丁、测试名与退出码、可读证据清单、对上个阶段的兼容说明、失败和未完成项。未运行与未通过分开。只有 S5 用新增材料完成接入且 S4 回归通过，才算验证了同类扩展成本。
