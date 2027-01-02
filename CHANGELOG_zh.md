# 更新日志

本文件记录 DeerFlow 的所有重要变更。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本规范](https://semver.org/lang/zh-CN/)。

[English](./CHANGELOG.md) | 中文

## [未发布]

本节累积面向 **2.3.0** 里程碑（[2.3.0](https://github.com/bytedance/deer-flow/milestone/4)）的工作。

### 新增
- **扩展 API：** 扩展中间件新增显式的可选（opt-in）合同：可在首次模型调用之前结束回合。
  此前 `IsolatedMiddleware` 动态生成的包装子类会丢失 LangChain 的 `__can_jump_to__` 元数据，
  在 `before_model`/`abefore_model` 上声明 `@hook_config(can_jump_to=["end"])` 的扩展会被静默忽略。
  宿主现在只在这两个钩子上转发 `"end"`；其他跳转边与目标（`"model"`、`"tools"`、`before_agent`、
  `after_model`、`after_agent`）一律不接线，运行期不支持的 `jump_to` 请求会被剥离并给出警告级
  `Diagnostic`，而不是抛出路由 `KeyError` 或绕过每轮初始化、响应守卫与退出清理。未携带助手消息的前置模型
  提前结束会追加带中间件注入溯源的兜底 `AIMessage("No response generated")`；网关 `RunJournal` 会记录已
  接纳的提示词、中间件补写的工具结果、Steer 输入与显式回复，使检查点与事件流视图保持一致。
  文档见 `backend/docs/RUN_EVENT_STREAM.md`。([#9961])
- **沙箱：** 核心沙箱消费方现在通过能力目录（catalog）解析 provider 行为，而不是硬编码名称，
  运维工具也接受内置短 ID。沙箱预热放弃了对 `AioSandboxProvider`/`VeFaaSSandboxProvider` 类名后缀的白名
  单，改用 `resolve_sandbox_capabilities(...)`，即使热重载之后也遵循启动绑定时固定的 `supports_prewarm`，
  并对空白或未知的 provider 失败关闭；`lark-cli` 检测改为按 `lark_cli_runtime_mode` 能力（`remote_probe`、
  `local_mount`、`none`）分支，因此裸的 `"aio_sandbox"` 子串不再匹配，只含空白字符的 `provisioner_url`
  会在不发网络请求的情况下失败关闭。`scripts/sandbox-mode.sh`、Docker 启动器、`scripts/doctor.py` 与
  `bench_prewarm.py` 识别短 ID `aio` 以及规范与遗留的 AIO 类路径，E2B/VeFaaS 在统一校验报告过未知键之后
  不再重复该警告。AST 边界守卫把 community 沙箱导入与 provider 名称字面量挡在核心模块之外。
  文档见 `docs/guide/sandbox.md`。([#10113])
- **扩展：** 运行时安装的扩展可以保存在代码目录之外的持久化目录中。设置 `DEER_FLOW_EXTENSIONS_DIR` 后，
  `deerflow extensions install` 会将包写入 `<dir>/installs/<distribution>/site-packages`，
  并在 `<dir>/manifest.json` 中记录扩展的精确版本、`artifact_sha256` 摘要、安装器和解析出的依赖。
  安装过程不会修改虚拟环境或 `config.yaml`，因此 `config.yaml` 仍可使用只读 ConfigMap 或只读绑定挂载。
  启动时，Gateway 将持久化目录的 `site-packages` 追加到宿主搜索路径末尾，优先使用镜像内的版本；
  随后将清单条目合并到 `plugins:` 列表末尾，以 `config.yaml` 中的配置为准。若依赖要求未满足，系统会报告
  诊断信息。对于使用 `--required` 安装的扩展，这种情况会导致启动失败，直到执行
  `deerflow extensions disable`。若镜像或 `config.yaml` 已提供该发行包，或存在依赖冲突，系统会拒绝安装。
  升级时，系统先以原子方式发布新版本，再重写清单。Compose 和 Helm 在 `/var/lib/deer-flow/extensions`
  挂载持久卷。([#9768])
- **沙箱：** 沙箱配置现在在每个进程内、任何提供方构造之前完成校验与绑定。
  Gateway 启动此前只在 `langgraph_runtime()` 内部校验沙箱设置，而启动时即执行的 Redis Cluster 预热在此之
  前已调用过 `get_sandbox_provider()`，因此无效配置可能先构建出提供方，且携带不兼容沙箱配置的第二个 host
  或嵌入式客户端会悄悄混用进程级全局状态。新增的 `bind_sandbox_config()`、
  `check_sandbox_config_compatible()`、`get_active_sandbox_binding()` 与 `SandboxConfigBindingError` 由
  `deerflow.sandbox` 导出，跟踪唯一活跃的 `EffectiveSandboxBindingSpec`：等价的规范化配置复用该绑定，
  冲突的候选在改动任何全局状态、单例或提供方之前快速失败并给出不含机密的错误，热重载 `config.yaml` 时绑
  定与提供方保持固定直至重启。Gateway 的校验现在先于 Redis Cluster 预热运行，`DeerFlowClient` 在发布候选
  配置之前先校验并绑定，若单例应用失败则回滚。文档见 `docs/guide/sandbox.md` 与
  `backend/docs/CONFIGURATION.md`。([#9761])
- **agents：** 压缩之后，委派上下文会保留已完成任务结果的可读摘录。摘要可能记录了三份子智能体报告已完成，
  却丢掉了埋在报告中段的引文，而委派账本的 120 字符预览只显示每份简报的结尾，lead 由此失去了它当初委派任
  务所要的证据。当压缩导致某个可见的已完成任务的结果引用在活跃工具消息中缺失时，
  `DurableContextMiddleware` 现在会渲染一个单独的 `Additional task excerpts` 区块：
  符合条件的任务共享账本 6,000 字符预算的剩余空间，每份已存储的简报最多显示前 400 个转义后的字符，
  标签与分隔符计入同一预算，并应用既有的 PII 脱敏。摘录位于自己的持久区块中，因此首次压缩加入它们时无需
  重发未变化的账本，提示缓存前缀、已存储的简报与工具 API 都保持不变。随委派账本默认开启；
  文档见 `docs/guide/subagents.md`。([#9832])
- **agents：** 管理员可以把自定义智能体分享给 OIDC 组。`auth.oidc.providers.<id>.groups_claim` 指定列出
  用户所属组的声明。每次 SSO 登录成功后，系统都会替换该用户已保存的组成员关系。不同身份提供方的同名组
  彼此独立。如果管理员移除 `groups_claim`，用户下次通过该提供方成功登录时，系统会清空该用户已保存的
  组成员关系，即使提供方仍返回原来的声明。用户可能因此无法再使用分享给这些组的智能体。
  分享通过 `GET` 与 `PUT /api/agents/{name}/shares` 管理，
  它们需要交互式管理员会话（PAT 得到 403）以及 `agent_storage.backend: db`（文件后端回答 409）。
  成员会看到带有 `shared: true` 的智能体，并用自己的线程、记忆与凭据运行它；同名时自己的智能体优先，
  写入回答 403，`update_agent` 工具拒绝操作。只有其属主仍是启用的管理员时分享才生效，
  且一个组不能持有来自不同属主的两个同名智能体。迁移 `0070` 新增 `user_groups` 与 `agent_shares`。
  文档见 `backend/docs/API.md` 与 `backend/docs/SSO.md`。([#9705])
- **渠道：** 定时任务结果可以推送到钉钉私聊，与飞书、企业微信、微信和 QQ 看齐。
  设置→通知新增“钉钉（仅私聊）”开关，默认关闭；群聊永不接收通知，任务与 Goal 通知还需要逐事件开关。
  私聊必须绑定当前机器人：在用户发送新的 `/connect` 码之前，较旧的绑定会把开关藏在一个提示与“关联私聊”按
  钮之后。`GET /api/channels/providers` 报告 `private_notification_ready` 与
  `private_notification_restricted`（在 `allowed_users` 之外：无开关），偏好设置端点接受并返回
  `dingtalk`，`null` 将其重置为关闭。每条排队通知都记录其绑定与机器人，并在启动之前、
  即将发送之前各复查一次，因此断开连接或切换机器人会让已在排队等待的通知停止。
  连接失败抛出 `ChannelUnavailable` 并重试；过期绑定经由新增的 `InvalidNotificationTarget` 终局失败。
  ([#9692])
- **沙箱：** 运维人员现在可以调节新 AIO 沙箱 Pod 的就绪轮询速度。provisioner 此前把两个就绪探针字段都固
  定为五秒，因此已经在提供 HTTP 服务的沙箱仍会让 Gateway 在 Service 上等待。
  `provisioner.sandboxReadinessProbe.initialDelaySeconds` 与 `periodSeconds` 在 Helm 中独立设置各字段（渲
  染时校验；初始延迟可为 0，周期至少为 1），独立运行的 provisioner 则接受
  `SANDBOX_READINESS_INITIAL_DELAY_SECONDS` 与 `SANDBOX_READINESS_PERIOD_SECONDS`，在启动时校验。
  两者的默认值仍为五秒。探针仍是沙箱端口上的 `GET /v1/sandbox`，存活探针不变；只有来自更新后 provisioner
  镜像的新 Pod 会使用这些设置。在该 PR 的集群测量中，`1`/`1` 的取值把从创建到首次读取技能的中位时间从
  13.2 s 降到 7.2 s。文档见 `docs/guide/sandbox.md` 与两份 provisioner README。([#9749])
- **子智能体：** 为避免重复写入外部系统，可在升级所有批处理 worker 后设置
  `subagent_batches.recovery_policy: conservative` 并重启 Gateway。每个批次沿用提交时的恢复策略
  （默认为 `retry`）。在 `conservative` 模式下，如果 worker 在记录派发意图后、保存结果前停止，
  或任务在派发后执行超时，系统会将该条目标记为 `outcome_unknown`。此时既不能自动重试，也不能
  手动重试。依赖该条目的任务和主智能体的接续任务会等待，独立条目仍可继续执行。([#8011])
- **沙箱：** 特定 provider 的沙箱设置有了经过校验的归属：`SandboxConfig.options` 是新增的仅在启动时读取
  的映射（默认 `{}`；修改它需要重启 Gateway），新文件 `deerflow/sandbox/config_validation.py` 中的
  `resolve_and_validate_sandbox_config()` 会把任何被接受的配置形态转换成一个不可变的
  `EffectiveSandboxBindingSpec`，带确定性的 SHA-256 `config_fingerprint`，加载时不导入任何 provider SDK。
  全部 8 个内置描述符都拒绝未知的选项键，因此 `sandbox.options` 下的拼写错误会快速失败；
  遗留键与 options 的四情形冲突矩阵会带着弃用警告迁移顶层遗留键，只在两种写法的规范值一致时同时接受二者，
  并对两种写法哈希出相同结果。错误只报告字段路径，绝不报告原始值；`hide_input_in_errors` 覆盖沙箱配置模
  型；`aio` 短 ID 在校验时获得与完整类路径相同的 provisioner 环境校验。解析必须在同步启动期间或工作线程
  中运行，绝不能在事件循环上运行。文档见 `backend/docs/CONFIGURATION.md`。([#9581])
- **模型：** 模型档案可以通过 `models[].request_admission.tokens_per_minute`（在必需的
  `requests_per_minute` 之外）选择加入共享的滚动令牌预算；`output_reserve_tokens`（默认 0）为每次尝试预
  留固定额度。每个提示都会离线估算——系统内容加上绑定的工具或旧式 function 声明，经 LangChain 的估算器计
  算，并带有基于长度的回退与至少计 1 个令牌的最低收费——缓存命中不消耗任何额度。在 FIFO 锁之下，
  队首请求的权重会对照滚动 60 秒预算检查，与 RPM 节流及组内共享的 429 冷却一起生效，
  因此一个账户的预算跨线程与事件循环保持一致，过大的估算会在本地失败而不发出请求。失败的尝试保留其预留，
  因此中间件重试会重新进入准入，流回退消耗一次预留。共享同一预算的档案使用显式 `group`；
  移除两个键即恢复仅 RPM 的行为。文档见 `backend/docs/CONFIGURATION.md`。([#9666])
- **搜索：** Serply 的 `web_search` 在 `search`、`news` 与 `scholar` 垂直领域上支持部署级的
  `include_domains` 与 `exclude_domains` 过滤器，遵循共享的 DuckDuckGo 域名规则：每个列表至多 10 个域名，
  精确匹配主机或子域名，且排除优先。过滤在本地基于原始结果 URL 进行，先于 `max_results` 的应用，保持原有顺序，
  不改写查询也不发送额外请求，因此激活的过滤器可能返回空的 `results: []` 信封；而在两个列表都禁用时，空搜索
  仍返回 `No results found` 错误。在 Scholar 上由文章链接决定行的去留，当 PDF 链接落在过滤器之外时
  `pdf_url` 会被清空；无效的域名列表在任何请求发出之前即失败。文档见 `docs/guide/skills-and-tools.md` 与
  `backend/docs/CONFIGURATION.md`。([#9570])

- **循环检测：** 循环检测在精确调用哈希层旁边新增两个停滞层。`pingpong_cycle` 捕捉周期为 2/3
  的交替（例如 `bash` → `read_file` → `bash` → `read_file`），它们从不产生两个连续相同的调用；
  `jitter_stagnation` 同时捕捉近似重复的重试（在受跟踪工具上归一化 token 相似度达到或超过
  0.55）以及持续命中同一具体错误签名、其间没有任何文件写入或成功的差异极大的命令。错误签名保
  留最具体的异常名称或 HTTP 状态，因此文件编辑之后 `ImportError` 变成 `AssertionError` 算作进
  展并重置连击，而只在同一目标上轮流翻过各错误类别、零次成功运行的编辑仍会升级。`read_file` 不
  进入抖动跟踪，因此顺序分页读取从不告警。停滞检测默认开启，把
  `loop_detection.stagnation_detection_enabled` 设为 `false` 即可关闭；阈值为
  `pingpong_warn_cycles`（2）、`pingpong_hard_cycles`（3）、`jitter_warn_threshold`（3）、
  `jitter_hard_limit`（5）与 `jitter_similarity_threshold`（0.55）。文档见
  `backend/docs/LOOP_DETECTION.md`。([#9375])

- **计算机操作：** Computer Use 第二阶段在 Web UI 中新增带人类接管的实时桌面视图、能力中心设置
  面板、经审批把关的密钥输入、Kubernetes 桌面模板以及纯 MIT 桌面运行时。拥有活跃桌面会话的线程
  以一个 Desktop 面板收尾，其中显示控制器状态、租约倒计时与来自 `/computer/stream` 的实时帧；
  `computer_takeover` 请求会渲染一张带 Take over、Release、Done 与 Cancel 的卡片，且只有在该浏览器
  持有控制权时，指针与键盘输入才会到达桌面（`local_cua_driver` 会话显示 “Live view
  unavailable”）。能力中心新增 Computer Use 面板，显示运行时、就绪状态与每个带稳定代码的阻塞项，
  并只在 backend 允许宿主安装处显示 Install 按钮；能力列表携带可选的 `computer_use` 对象，列表与
  `install()` 使用相同的安装条件。运维人员可在 `computer_use.secrets` 中将密钥引用名映射到
  环境变量名。`computer_type_secret` 按引用输入密钥，Gateway 在执行时读取密钥值并将其发送给
  桌面运行时。输入操作的工具参数、审批卡片、`ToolMessage`、检查点、护栏输入、追踪和日志中
  均不包含密钥值。对于后续观察，DeerFlow 仅在无障碍树文本中对与当前密钥值完全匹配的内容
  脱敏。屏幕截图仍可能显示密钥，环境变量变更或删除后，旧值也不再脱敏。注册该工具需要将
  `computer_type_secret` 加入 `hitl_approval.always_ask_tools`。
  在 Kubernetes 上，`docker/provisioner/desktop.py` 和 Helm chart 的 `computerUse.desktop`
  配置会生成非特权桌面 Deployment 和 Service，并始终包含入站和出站 NetworkPolicy。网络隔离依赖
  集群的 CNI 执行这些策略。出站策略允许访问 DNS 和公网，内置规则会排除私有、链路本地、
  元数据、回环和 NAT64 映射网段。若 Pod 或 Service 的 CIDR 超出这些范围，需将其显式加入
  Helm 的 `computerUse.desktop.networkPolicy.extraBlockedCIDRs` 或 provisioner 的
  `DESKTOP_EGRESS_BLOCKED_CIDRS`。桌面镜像由运维人员提供，没有默认值。
  `docker/desktop-bridge/` 新增纯 MIT 的 `remote_cua` 运行时——Xvfb 上的 Firefox ESR 驱动 MIT 的
  `cua-driver`，其后的 bridge 提供 `CuaRemoteBackend` 已经使用的接口，按会话标签保持一条驱动连接，
  只转发八个工具及其参数，在前台交付输入，把按元素标记输入转换为先点击后输入，并在每次对话后
  重置应用；一个可选加入的 Compose overlay 在本地构建它，且不发布镜像。文档见
  `docs/guide/computer-use.md`、`backend/docs/CONFIGURATION.md` 与 `docs/capability-center.md`。
  ([#9105])

- **扩展：** 扩展现在可以为 DeerFlow 自身不读取的上传格式注册转换器。`deerflow-extension-api` 新增的
  `DocumentConverterRegistry` 能力（0.2.15 升至 0.2.16，增量式）允许 `install()` 调用
  `document_converter(name, suffixes, convert)`，传入一个把单个文件转换为 Markdown 文本的同步可调用对象；注册表会拒绝畸形名称或后缀、
  DeerFlow 自行转换的后缀、`.md` 伴随后缀以及重复的转换器名称或后缀，注册失败会带原因中止扩展加载。
  执行转换时，`CONVERTIBLE_EXTENSIONS` 中的格式由 DeerFlow 自行处理。Gateway 上传文件和读取项目文档时，
  无论是内置格式还是扩展支持的格式，都需要启用 `uploads.auto_convert_documents: true` 才会生成 Markdown。
  内嵌客户端的 `upload_files` 仅对扩展转换器应用此设置，即使关闭该选项也会尝试转换内置格式。如果在文件暂存后、
  发布前安装或移除了对应的转换器，队列中的原文件仍会发布，但不会为受影响的格式生成 Markdown 伴随文件。
  `TestRegistry(document_converters=True)` 会为扩展测试记录注册。文档见 `backend/docs/FILE_UPLOAD.md`、
  `backend/docs/API.md` 与前端扩展参考。([#9465])

- **中间件：** 上下文预算护栏现在用 provider 自己的用量报告校准 token 估算，并把绑定的工具 schema 计入。`ContextBudgetMiddleware` 此
  前将基于字符的原始估算与模型的 `context_window` 比较；多字节文本（尤其是 CJK）会让估算偏低，因此一个请求可能通过护栏检查，却仍被 provider 以 400 上下
  文长度错误拒绝。护栏现在把请求消息、静态系统提示与绑定的工具 schema 一起计数，并且当先前一条助手消息携带 provider 上报的用量总量时，按
  `SummarizationMiddleware` 已有的做法上调估算（钳制到 1.25 倍），使被低估的请求在到达 provider 之前就被裁剪，而不是让该轮失败。
  `trim_messages_to_budget` 和工具输出摘要步骤都使用护栏的计数器，确保裁剪过程中的估算口径一致。
  丢弃消息单元后，内置计数器可跳过部分全量统计。通过 `token_counter=` 传入的自定义计数器仍会收到
  完整的剩余消息列表。文档见 `backend/docs/summarization.md`。([#9415])

- **扩展：** 扩展现在可以显式发现宿主可选的注册能力，而不必桩掉无关的注册表方法，并且无需
  harness 即可测试这一路径。`deerflow-extension-api` 0.2.15（增量式；`ExtensionRegistry` 不变，
  因此独立的结构化注册表与既有宿主继续工作）新增可在运行时检查的 `CapabilityLookup` 协议以及
  `lookup_capability(registry, type)`——当宿主既不提供查找也不提供所请求的能力时返回 `None`
  （支持与否绝不从遗留方法或无关的 `capability` 属性推断）——以及 `require_capability(...)`，
  当扩展没有它便无法工作时抛出 `CapabilityUnavailableError`（一个代码为 `CAPABILITY_UNAVAILABLE`
  的 `HostCapabilityError`）；两者在句柄不匹配时都抛出 `TypeError`。宿主注册表通过它提供
  `RunEventStoreRegistry`：返回的句柄只暴露 `run_event_store(name, factory)`，其作用域限于活跃
  安装的归属、标记/回滚与丢弃，并保留重复名称与保留名称的 `ValueError` 诊断，而直接的
  `registry.run_event_store()` 调用仍然可用。扩展可以用 `deerflow_extension_api.testing` 中新增
  的仅依赖标准库的 `TestRegistry` 来演练安装期选择加入：`TestRegistry(run_event_stores=True)`
  记录工厂与服务以供检查，`provide(RunEventStoreRegistry, handle)` 提供自定义策略。文档见
  `frontend/src/content/en/harness/extensions/reference.mdx`。([#9374])

- **模型：** 模型档案可以声明一条由其他已配置模型组成的 `fallbacks` 链，在其 provider 持续不可用
  时切换过去。在档案中加入 `fallbacks: [backup-model]` 后，当一次瞬态失败耗尽其重试预算、突发
  速率限制命中、返回了空响应或熔断器打开时，运行会按声明顺序、一层深度在第一个可用的备份模型上
  继续；上下文溢出、认证、配额与一般性错误绝不切换，因为它们对请求是确定性的，而不是发生中断的
  证据。加载配置时，系统会拒绝空白名称、重复项和自引用。每次装配智能体时，系统会对未知模型名
  发出警告并跳过该项，逐一检查调用方对其余备份模型的 `model:use` 权限，并预先构建已授权的模型。
  即使主模型恢复，本次运行仍继续使用备份模型。所选模型保存在本次运行的上下文中，因此各次运行
  即使共享缓存的编译图，也不会继承彼此的回退状态。切换后以备份模型的配置为准。
  更小的 `context_window` 会在首次调用备份之前重新应用于外发请求，备份自身的视觉能力决定内容
  规范化，熔断器以模型为键，因此备份由全新的熔断器守护，而主模型的失败历史得以保留。每次切换
  都会发出一个 `llm_model_fallback` 自定义流事件，指明失败的模型、所选回退与原因——Web 客户端
  以 toast 形式显示——且运行元数据记录已解析的链。回退继承运行的思考与推理力度请求，但不继承
  主档案的采样覆盖；中间件发布策略按名称、provider、模型与 provider 设置的哈希携带有序链——绝不
  携带凭证值。范围覆盖 lead 智能体、内嵌的 `DeerFlowClient` 运行与子智能体。此变更将
  `config_version` 升至 70。文档见 `backend/docs/CONFIGURATION.md`。
  回退激活现在会在绑定请求、修改 `state.active` 或将回退标记为已尝试之前，先检查每个回退自身的熔断器，
  因此熔断器已打开的回退不再毒化运行的其余部分——被跳过的回退保持未尝试状态，恢复之后仍可被探测；
  当请求准备失败或回退事件发出抛出任何异常（包括 `asyncio.CancelledError`）时，`half_open` 探针都会被释
  放，而不是让熔断器卡死在 `half_open` 且没有过期时间、后续每次调用都以 `CircuitBreakerOpen` 快速失败。
  ([#9252], [#9644])

- **模型：** 受管 provider 列表新增 `minimax-token-plan` 与 `minimax-cn-token-plan` 预设，对应
  MiniMax 的 Token Plan 端点（`https://api.minimax.io/v1` 与 `https://api.minimax.cn/v1`）——它们
  以与普通 API 分开的密钥和计划计费，`minimax` 与 `minimax-cn` 条目保持不变。在 Token Plan 预设
  上，`DeepSeek-Flash` 声明视觉输入与可选思考：启用思考会发送
  `extra_body.thinking.type=adaptive`，禁用则发送 `disabled`，因此模型可以在不思考的情况下运行。
  `MiniMax-M4` 与 `MiniMax-M3.1-Flash` 在新 provider 上保持其视觉与必需思考能力。
  `backend/docs/CONFIGURATION.md` 列出了这两个预设。([#9258])

- **沙箱：** `str_replace` 接受 `edits` 批次，可在单次调用中对一个文件应用多处替换。参数契约现在
  由 schema 强制，并由面向模型的工具 schema、工具审批与执行共享：调用要么是 `old_str`/`new_str`
  （可选 `replace_all`），要么是非空 `edits` 列表，绝不能两者兼有；null 或未知参数会被拒绝，拒绝
  消息保留该工具的恢复提示。批次在写入任何内容之前对照文件的一个锁定快照校验：每个锚点必须在
  原始文件中恰好出现一次，且不得与其他锚点重叠；缺失或重复的锚点会以 1 起算的编辑位置拒绝整个
  批次；空的 `new_str` 删除其锚点；成功的批次恰好执行一次 provider 写入，并保留文件的行尾。先读
  后写门槛与 HarnessGuard 的 Python/JSON 语法检查针对同一个锁定快照运行——语法检查校验合并后的
  结果，会使有效 JSON 文档变空的批次会被阻止——且每个启用的守卫必须匹配工具调用的 ID 与路径，
  否则工具拒绝写入。被阻止写入时的载荷省略覆盖 `edits` 字段，审批卡片按提交顺序为每次编辑渲染
  一个 diff。在 Gemini 上，该工具经 `parameters_json_schema` 绑定，因为 provider 的 OpenAPI 转换
  丢掉了批次参数的可选形态，且该包装现在适用于每个 Gemini 模型，而不仅是 3.8 Flash。文档见
  `docs/guide/sandbox.md`。
  单次 `str_replace` 编辑现在对照同一份锁定的快照校验，而不是各自读取：写前读取标记以及（启用时的）完整
  HarnessGuard Python/JSON 候选检查，都在写入任何内容之前于沙箱文件锁下的一次读取上运行，
  因此一次成功的编辑恰好执行一次读取与一次写入——HarnessGuard 此前会额外添加第三次完整读取并把替换计算两
  遍，而在 AIO 上每次读取都会重新下载文件——现在即使旧文本仍然匹配，过期的读取标记也会阻断编辑，
  从而关闭了另一位写入者在预检与编辑之间改动文件的窗口。`write_file`、以相同名称注册的替换工具，
  以及带显式注入内容读取器的单次编辑，保留其原有预检检查。([#9190], [#9404])

- **博客：** 文章可以列出多位作者。文章 MDX front matter 中的 `authors` 数组，每个条目含必填的
  `name` 加可选的 `url` 与 `email`，会在博客列表与文章页面的标题下渲染：带 URL 的名称成为
  HTTP(S) 个人资料链接，单个作者的邮箱显示为可见的 `mailto:` 地址，多位作者则获得信封图标，悬停
  提示会揭示地址。条目会被校验并丢弃无效者——`javascript:` URL 与格式错误的邮箱从不渲染，只有净
  化后的名称与个人资料 URL 会进入 Next.js 文档元数据。当 `authors` 缺失或不含有效名称时，单作者
  字段 `author`、`authorUrl` 与 `authorEmail` 仍是后备，而没有任何名称时会省略署名。署名由
  remark 插件插入到文章第一个可见的 H1/H2 标题（front matter 或 Setext）正下方，标题锚点不受影
  响。文档见 `docs/guide/blog.md`。([#9343])

- **搜索：** You.com 的 `web_search` 支持部署级的 `include_domains` 与 `exclude_domains` 选项，按
  URL 主机与子域在本地对 web 与新闻结果做后置过滤，与 DuckDuckGo/Serper 的过滤校验器
  （`deerflow.community.search_filters`）及其规则共享：每个列表至多 10 个域名、按精确主机或子域
  匹配且排除优先、没有补量请求，且 `max_results` 作用于过滤后幸存的行。过滤在有无 API key 时均可
  工作，并在事件循环之外运行，因此匹配国际化主机绝不会阻塞循环；设置了任一过滤集时，上游为空
  或全部被过滤的响应返回 `[]`，而在没有过滤器时，既有的 `No results found` 错误保持不变。无效
  设置会在任何请求之前失败，错误及其日志只携带字段名与原因。文档见
  `backend/docs/CONFIGURATION.md` 与 `docs/guide/skills-and-tools.md`。([#9292])

- **调度器：** 已登录且具备相应接口权限的系统管理员可以通过 `owner_user_id` 列出、查看或暂停其他用户的定时任务，即使该账号已停用。
  指定所有者时，接口仅返回任务 ID、标题、状态、下次运行时间和当前运行状态。暂停任务不会改变其执行身份。([#8620])

- **上下文：** composer 在模型选择器旁新增一个只读上下文环，用于分解模型实际接收到的请求，而不仅是 checkpoint 消息。开启 `token_usage.enabled` 后，打开该环会列出五组的近
  似 token 计数——系统提示词、工具（内置 / MCP）、技能、记忆与上下文、对话——以及剩余空间。新增的只读 `ContextUsageMiddleware` 在
  `SystemMessageCoalescingMiddleware` 紧外侧捕获快照，使注入的消息保持其来源；它从不改写请求，计数搭载模型节点的响应，且只有整数计数会被持久化。可选的每模型
  `context_window` 字段现经 `/api/models` 暴露：有窗口时，每个份额与剩余空间都相对于它；没有窗口时，环切换为虚线轨道，份额相对于已使用的 token，且 `percentage` 与
  `remaining_tokens` 为 null。`GET /api/threads/{id}/token-usage` 新增可空、增量式的 `context_usage.breakdown` 对象；
  `deerflow_context_usage` 标记是服务器所有的消息元数据，会在两个 Gateway 输入边界处被剥离，使客户端无法伪造计数。过期处理是失败关闭的：手动压缩会清除该标记，快照之后跟着工具输出时会被
  跳过，直到下一次模型调用。计数使用 LangChain 基于字符的近似 (~4 chars/token)，与现有的量表一样会低估 CJK。文档见 `docs/guide/context.md`。([#8237])

- **前端：** 工作区侧边栏菜单现在可以由用户自行排列。一个固定的 **More** 条目对所有用户都位于
  主菜单末尾，其中的 **Customize menu** 会打开一个含 Main menu 与 More 分组的对话框：拖动行的
  手柄可在组内重新排序或在组间移动，箭头按钮以键盘完成同样的移动，Escape 取消拖拽且不保存。
  **New chat** 保持在菜单上方固定且不可移动；可配置核心条目（搜索、聊天、智能体、定时任务、
  Token 用量、能力中心）的出厂顺序不变，且每次更改都会立即持久化。该布局是设备本地的：它存储在
  带版本的 `deerflow.local-settings` 键下新增的 `navLayout` 字段中（版本 1），因此登录同一浏览器的
  账号共享它，另一浏览器保留自己的，而未知版本或畸形的已存布局会回退到出厂顺序，较新版本新增的
  条目按其默认顺序所指的位置插入。访问闸控仍然生效：当前用户无法访问的条目（无 `runs:read` 时的
  Token 用量）既不渲染也不在对话框中提供，功能被禁用的条目（agents API 关闭时的智能体）保持
  可见、可移动并灰显，并附既有的 “Feature not enabled” 原因，而降级但可用的页面（调度器暂停时的
  定时任务）保持为普通链接。搜索可以被折叠进 **More**，而 `Cmd/Ctrl+K` 仍可打开它；插件与扩展
  条目保持在对话框之外的既有 Extensions 分组中，对话框经 `next/dynamic` 基于 `@dnd-kit`
  sortables 懒加载。文档见 `docs/guide/workspace.md`。([#8315])

- **协调器：** 后台 worker 现在可以从主 composer 直接被引用：可用 `@` 提及，或在 worker 面板与 Session Relations 卡片上使用一键的 “Reference in
  main chat” 按钮。后端会针对所有者与 `parent_thread_id` 校验客户端提供的每个 `worker_references[].task_id`（每条消息最多 8 个），然后把已验证
  worker 的仅请求内 JSON 快照作为不受信任的 `HumanMessage` 注入，为被提及的出现位置打上互不冲突的 `[worker_ref_N]` 标记并与 `ref_key` 条目配对，使同一
  `@Title` 的重复出现或纯文本出现都保持无歧义；引用在关联的澄清回复之间持续存在，并在任何终态助手回复处停止。lead 提示词新增静态指引，要求把每个标记匹配到其条目并经由后台任务工具行动。编辑并重跑以
  UTF-16 `mention_spans` 跨文本编辑跟踪所选 worker，并以 409 拒绝含义不明的重复标题编辑，而不是悄悄重新绑定；输入润色通过保留的 `[[DEERFLOW_REF_N]]` 占位符对所选
  引用做往返处理，若润色破坏映射则失败关闭。`MentionPicker` 新增可搜索的 Background workers 分组（按标题、状态、目标片段或任务 ID）；已发送消息显示可点击的
  `WorkerReferenceChip` 徽章，点击可重新打开 worker 面板；草稿仍持有内联引用时，忙碌轮次的提交被阻止。文档见 `docs/guide/knowledge-retrieval.md`。
  mention 跨度现在能在模型控制前缀之后存活：`workerReferenceMetadata` 此前针对完整的 composer 文本计算
  UTF-16 `mention_spans`，而 `modelTaskInput()` 会剥离该前缀并修剪前导空白，于是未平移的跨度会让该引用在
  后端校验中被丢弃，或者——当两个后台 worker 共用同一标题时——把第一个 worker 的跨度重新绑定到第二个出现位
  置；mention 现在跟随被移除前缀的精确偏移，主聊天页与自定义智能体聊天页在显示与编辑时恢复该偏移，
  而完全位于前缀内的 mention 会被丢弃，而不是落到带相同标签的纯文本上。([#8959], [#9833])

- **前端：** 后台 worker 在主对话中获得一等公民的 Web UI 界面。`BackgroundTaskReceiptCard` 渲染在 `start_background_task` 工具消息上，带有实时状
  态更新与一键 `View` 入口；可折叠的浮动 `SessionRelationsCard` 列出线程的活跃与历史 worker；可调大小的 `WorkerThreadPanel` 抽屉打开 worker 的实时进度
  流，并带有扩展的 `Artifacts` 下载列表。共享的 `WorkerComposer` 把 worker 草稿、附件与每次暂停的回复草稿同父聊天的输入状态隔离开，按任务、execution、暂停类型与中断 ID
  作键。当 worker 等待文本回答时，会随待回答的问题出现一个显式的回复 composer；澄清卡片只绑定活跃暂停的 `request_id`，工具审批保持内联，worker 授权过期时会出现
  `WorkerAuthorizationAlert`，在所有者经由 `PUT /api/coordination/tasks/{id}/authorization` 续期之前禁用回复。展开的受管 worker 视图把
  composer 限制为纯文本，使 Stop 与 `cancelCoordinationTask` 对齐，把澄清回复经 `/resume` 携带 `expectedExecutionId`
  /`expectedInterruptId` 路由，并在已完结的 worker 上显示 “Sending will reopen this worker” 提示。英文与简体中文文案随
  `coordinationTasks` 提供，`docs/guide/workspace.md` 记载了这些流程。([#8958])

- **协调器：** 对话新增持久的后台 worker：lead 智能体可以启动一个长时间运行的 worker 任务，继续聊天，并在 worker 完成、失败或需要输入时被唤醒。新增的
  `start_background_task`、`send_task_followup`、`get_background_task` 与 `cancel_background_task` 工具创建并管理绑定到父线程的
  协调任务，带有绑定到消息的提交键以支持幂等重放。创建、分配、grant 与初始执行在同一个事务中提交，因此创建后立刻重启 Gateway 也能干净恢复；受管 worker 线程被排除在普通的线程、项目文件与工作区搜索
  列表之外。持久的父级唤醒事件（`completed`、`failed`、`waiting_for_input`）会启动 `coordination_wakeup` 运行，并在启动时于锁下重新校验：过期的唤醒——暂停已
  被回答、worker 已取消、出现更新的父运行——会以 `interrupted` 退役而不调用父智能体；因崩溃或关停而中断的尝试会重试且不重复运行。
  `POST /api/coordination/tasks/{task_id}/resume` 要求 `expected_execution_id`，以 409 拒绝过期的暂停卡片；已完结的 worker 可以通过一
  条 follow-up 重新打开。`GET /api/threads/{thread_id}/coordination-tasks` 列出线程的 worker；Gateway 准入会剥离客户端伪造的 worker 与
  唤醒元数据，并从受管 worker 中剥离递归分派工具；删除父线程需要 `runs:cancel` 才能取消活跃的子 worker；迁移 `0068_coordination_parent_thread` 新增父
  线程、标题与唤醒状态列。
  `waiting_for_input` 暂停唤醒不再在其遮蔽它的中断回复仍可能回滚时就被当作过期而退役：
  当一条未准入的 resume execution（`admitting`、无 `run_id`）等待准入期间，`reconcile_wakeup()`、
  `suppress_wakeup()`、`bind_admitted_wakeup()` 与 `consume_wakeup_for_start()` 会在任务树锁下推迟这条未
  投递的唤醒，而经由 `abort_unadmitted_resume()` 的回滚会向恢复流程发出信号，使父对话仍能收到暂停通知；
  已经准入的唤醒 run 若在开始之前被中断，仍保留其 `run_id` 记录以供栅栏使用，但可以在该 resume 回滚之后
  重试。([#8957], [#9871])

- **扩展：** 扩展现在可以提供运行事件存储，方式与其提供知识 provider 相同。`ExtensionRegistry.run_event_store(name, factory)` 加入
  `deerflow-extension-api`（0.2.13 升至 0.2.14，增量式；默认返回 `False`），宿主会把注册的工厂收集进 `LoadedExtensions`。
  `run_events.backend` 变为经过语法检查的名称（`^[a-z][a-z0-9_-]{0,63}$`），Gateway 在 `load_extensions()` 之后对照自己的扩展快照解析它：未知名
  称，或加载失败的 provider 插件，都会以一条消息终止启动，消息中列出该 backend、扩展提供的 backend 与失败的扩展，并且绝不回退到其他 backend。内置名称（`memory`、`db`、
  `jsonl`）、重复项与未通过语法检查的名称都会被拒绝，`producer_fencing: strict` 仍要求 `db`。使用内置 backend 的部署不受任何影响。([#9178])

- **工作区：** 在 `config.yaml` 中设置 `sidebar_run_status: true` 并刷新工作区，即可在侧边栏的最近聊天和项目聊天中显示运行状态。此功能默认关闭。
  圆环表示排队或运行中，悬停可查看具体状态。琥珀色问号气泡表示等待输入或审批，蓝点表示已完成，红点表示失败或超时。灰色时钟表示定时任务正在等待运行。
  未关联聊天的任务仍留在“定时任务”页面。查看结果后，当前浏览器会清除对应的圆点。手动停止的运行不显示标记。
  侧边栏通过刷新共享的线程和定时任务列表获取状态，无需逐个加载聊天内容或运行历史。([#9063])

- **子智能体：** `batch_task` 新增可选的 `item_template` 参数，作为 `items` 的替代，适用于各条目仅差一个编号的批次，例如处理 1..M 号分块文件。模板携带
  `prompt`（必填）、`key`（默认 `item-{n}`）与可选的 `acceptance_criteria`，每个字段在条目编号的位置持有 `{n}`；另有 `count` 与 `first`（默认 1）。
  一次调用只给出 `items` 与 `item_template` 之一；未知字段（包括 `depends_on`）会被拒绝，且只替换字面 `{n}`，其他花括号原样保留。在构建任何条目之前会先运行廉价的检查：
  `count` 对照提交方配置的 `max_items_per_batch` 校验；最先构建编号最大的条目，且 `count` 乘以其大小必须保持在 10,000,000 字符以内；
  某个已构建条目若违反 `BatchTaskItem` 限制，调用即失败并指明该条目，且不提交任何内容。构建之后，既有的提交键、重放与冲突处理照常适用，存储的条目与列出的条目看起来完全一致。
  每批条目上限 (100,000) 成为共享常量 `MAX_ITEMS_PER_BATCH_CEILING`；启用批次时，主智能体提示词的批次部分会指向 `item_template`。([#9081])

- **沙箱：** 崩溃的 AIO 沙箱容器现在会透明地重启。开启 AIO provider 的
  `auto_restart` 选项（默认开启）后，被跟踪的活跃容器与预热池容器会在获取期间接受健康检查，对异步调用方而言该检查在事件循环之外进行；`get()` 与 `get_scoped()` 仍保持纯内存查找，
  因此异步工具路径从不在循环上探测。确定性的死亡结果会把沙箱从每一处缓存中逐出——活跃缓存、预热池与线程映射——并经由带所有权围栏的不健康沙箱拆除流程将容器拆除，因此下一次 `acquire()` 会重建一个全新容器，
  运行中途崩溃之后的工具调用不再在 connection-refused 上循环。设置 `sandbox.auto_restart: false` 可跳过对缓存容器的健康检查，保留旧有的返回过期缓存沙箱的行为。
  Provisioner 对已知死亡世代的拆除现在以 `DELETE /api/sandboxes/{id}/recovery` 为目标，用前置条件固定 Pod UID 与 Service 世代，而不是按名称删除。
  ([#2844])

- **部署：** `make docker-start-nightly` 从 GitHub Container Registry 拉取并启动上游 nightly 镜像，无需
  本地构建。`scripts/deploy.sh start-nightly` 把 `docker/docker-compose.nightly.yaml` 叠加在生产 Compose
  栈之上，把 `frontend`、`gateway` 与 `provisioner` 服务固定到 `linux/amd64` 上各自的
  `ghcr.io/bytedance/deer-flow-*:nightly` 镜像，并以 `--no-build --pull always` 与 `--wait` 运行
  Compose。该栈复用生产的 `.env`、`config.yaml` 与沙箱选择，位于 `http://localhost:2026`；
  `make docker-stop-nightly` 停止它。文档见 `docs/guide/deployment.md`。([#9064])

- **脚本：** 新的维护者 CLI `scripts/score_issues.py` 为仓库 issue 建议审查优先级与路由动作，并在每个
  决策旁保留支持证据。它读取本地 issue JSON 或通过 `gh` 拉取 issue，每个 issue 花费一次普通模型调用
  （默认经 Responses API 使用带 `medium` 推理的 `gpt-6.1-terra`，兼容端点可用
  `--api-format chat-completions`），并把完整的标题与正文作为不受信任的 user-message 数据发送给固定
  的 system prompt 与严格的 8 字段输出 schema，impact 评分独立于建议的下一步动作。报告保留触发与
  后果的精确引文，校验来源子串、字段枚举与 extension-hook 一致性，无效或不完整的答案以
  `needs_review` 保持可见，而不是触发修复调用。报告默认只读；显式应用标签只使用仓库已声明的标签，
  核实 issue 身份，并保留现存的生效优先级标签。用法与输出字段记录在 `docs/guide/issue-triage.md`；
  最终决定由维护者做出。([#8213])

- **协调器：** `GET /api/coordination/tasks` 列出已登录调用方的顶层协调任务，因此重启后的客户端或
  第二台设备无需原始任务 ID 即可恢复其任务列表。该端点进行 `runs:read` 授权，在分页之前应用状态与
  项目过滤，并返回任务摘要及其保存的运行设置，按创建时间从新到旧、再按任务 ID 降序排列；现有详情
  端点继续提供分配、执行与授权状态。迁移 `0066_coord_task_list_index` 在
  `(owner_id, created_at, id) WHERE parent_id IS NULL` 上新增部分索引，SQLite 与 PostgreSQL
  都会反向扫描该索引以产出最新在前的分页。([#8567])

- **子智能体：** 子智能体交付物现在可以要求特定的顶层 JSON 键。普通 `task` 与持久化 `batch_task` 接受可选加入的 `json-keys` 判据，
  例如 `file:../outputs/grading.json json-keys:["summary","expectations"]`：只有当有界读取得到包含每一个所列键的 JSON 对象时判据才成立。
  多余的键与任何值（包括 `null`）都被接受；缺失键或非对象根则不成立；无效判据或无法完成的完整读取保持未验证。该判据复用既有的 50,000 字节 JSON 读取器与沙箱授权，
  既有 `json-valid` 语义与执行状态不变。([#8902])

- **TUI：** `deerflow threads list` 打印可供 `--resume` 使用的已保存线程，按最近活动优先排序，并给出每个线程的完整 id、最新 checkpoint 时间与标题。
  `--json` 使用内嵌客户端的既有 schema 输出一个文档 `{"thread_list": [...]}`；`--limit N` 限制列表长度（默认 20，仅接受正整数）；
  `Session.list_threads()` 向 `DeerFlowClient.list_threads()` 转发 `sort_by="updated_at"`。
  只有开头的 `threads` token 被保留，因此 `deerflow chat "threads list"` 仍把这些词发送给模型。
  `--resume` 现在先对照 checkpointer 检查精确的既有 id，再进行有界的标题搜索；复制并恢复的指引使用 `--resume=THREAD`，它接受以 `-` 开头的 id。
  文档见 `backend/docs/TUI.md`。([#8827])

- **计算机操作：** DeerFlow 新增可选的 Computer Use 能力，通过 Cua 驱动真实桌面：经 `cua-spacesd` 连接远程 Linux/macOS/Windows 主机，
  或经 `cua-driver` 驱动单用户本地桌面。通过新的 `computer_use` 配置段启用——`config_version` 从 68 升到 69，`enabled` 默认为 `false`。
  `ComputerSessionManager` 按 `(user_id, thread_id, thread_incarnation)` 划定租约作用域，仲裁 `idle | agent | human` 控制器，
  并以单调 `epoch` 使过期快照失效。`ComputerObservationMiddleware` 把截图与无障碍文本作为瞬态观察注入，仅保存在进程内存中——绝不持久化到 `ThreadState`、
  checkpoint 或分享中——且仅交互式 lead-agent 运行可以在既有 HITL 审批流程的把关下注册 `computer_*` 工具，
  `computer_request_takeover` 经 `human_input_request` 暂停运行以进行实时接管。远程后端经其 JSON-RPC `/mcp` 端点与 `cua-spacesd` 通信，
  没有新的核心依赖；本地驱动在 OS 文件锁下运行，
  其固定的 `cua-driver==0.68.0` wheel 在 SHA-256 校验之后按需安装到 `.deer-flow/integrations/cua-driver/site-packages`。
  Gateway 暴露 `GET`/`DELETE /api/threads/{thread_id}/computer/session` 与 `/computer/stream` WebSocket，用于实时查看、
  `takeover`/`release` 与人类输入；Nginx、Helm 与能力中心获得相应的 proxy 配置块与目录条目。文档见 `docs/guide/computer-use.md`。([#8886])

- **模型：** `MiniMax-M4` 加入 MiniMax 预设，并位居 `minimax` 与 `minimax-cn` 两个 setup-wizard 条目模型列表的首位；
  预设默认模型仍为 `MiniMax-M3`。新模型带有与 `MiniMax-M3.1-Flash` 相同的托管 provider 能力——视觉输入与必需思考（`dialect: none` 并保留推理历史）
  ——因此托管请求在任一端点都发送相同的形状。([#8946])

- **前端：** 聊天中的 Web 搜索 trace 步骤现在显示每个结果的完整来源 URL，并在可用时在标题旁显示纯文本摘要，因此无需打开原始工具 JSON 即可评判一个来源。摘要优先采用 `snippet`，
  回退到有效的 `content`；裸数组与 `.results` 信封经由同一路径渲染。行使用语义化的 `ul[role="list"]`/`li` 标记并以 index+URL 作为键，
  因此重复的 URL 在重渲染时仍保有各自的标题与摘要；安全 URL 保持为采用共享外链样式的锚点，空白标题回退为所显示的 URL，不安全 URL 经 `UnsafeLink` 保持不可点击。长标题、
  URL 与摘要在窄宽度下换行；渲染的摘要以省略号封顶于 1,000 字符并钳制为三行，URL 文本经百分比编码的 Unicode bidi 控制符做 LTR 隔离，使复制的文本保留锚点目标。后端 payload、
  API 与 provider 契约均无变化。([#8905])

- **MCP：** 共享的 stdio MCP 服务器现在可以用每个 DeerFlow 用户自己的凭据认证该用户，而不是所有人共用一个进程环境。stdio 服务器的 `user_auth` 新增 `env_var`，
  命名接收来自 `user_auth.users` 映射的调用用户凭据的子进程环境变量；stdio 的 `user_auth` 必须有 `env_var` 与 `on_missing: deny`，
  且不能与 `task_toolsets` 组合。被选定的 stdio 工具以经认证用户的凭据发现，且不进入部署级缓存，因此用户特定的工具目录不会在账号之间泄露。凭据在每次工具调用时从扩展配置重新加载：
  凭据缺失会使调用失败关闭，配置变化则告知调用者开始新的运行。池化会话以凭据代数 token 划定作用域，因此轮换凭据会退役旧会话；认证策略变化时过期会话被退役；
  经用户认证的 stdio 服务器被排除在 ACP 委派之外。([#8847])

- **部署：** 单主机 Compose 部署可以通过在 `DEER_FLOW_COMPOSE_ENV_FILE` 选定的部署 env 文件中设置 `DEER_FLOW_COMPOSE_POSTGRES=1`、
  `DEER_FLOW_POSTGRES_PASSWORD` 与
  `DATABASE_URL=postgresql://deerflow:${DEER_FLOW_POSTGRES_PASSWORD}@postgres:5432/deerflow` 来捆绑 PostgreSQL。
  新的 `docker/docker-compose.postgres.yaml` overlay 在内部网络上添加一个 PostgreSQL 16 服务，不发布宿主机端口，
  把数据持久化到 `postgres-data` 命名卷，向 Gateway 构建的 `UV_EXTRAS` 追加 `postgres`，并阻塞 Gateway 直到健康检查以应用用户身份经 TCP 登录成功。
  在空卷上，`docker/postgres-init.sql` 以 `NOSUPERUSER NOCREATEDB NOCREATEROLE` 创建该 `deerflow` 登录账号，
  作为 `deerflow` 数据库的所有者；引导管理员密码存放在单独的 Compose secret（`DEER_FLOW_POSTGRES_BOOTSTRAP_PASSWORD_FILE`，
  默认 `$HOME/.config/deerflow/postgres-bootstrap-password`）中，仅挂载进 PostgreSQL 容器。启用 overlay 时，
  `make prod-logs` 会跟随数据库服务，启动失败时会将其日志与 Gateway 的日志并列打印；即使在 env 文件被移除之后，`make down` 也会停止捆绑的数据库并保留其卷。
  该配置记录在 `docs/guide/deployment.md` ("Bundled PostgreSQL on one host")、`.env.example` 与部署指南页面中。([#8885])

- **沙箱：** 崩溃的 AIO 沙箱不再迫使工具重放当时在途的命令。provider 可以通过三个新的 `SandboxProvider` 方法选择加入实例恢复——获取一个实例引用、对其报告失败、
  释放它——其中 `SandboxInstanceRef` 把逻辑沙箱 ID 与具体客户端配对。AIO 率先加入；其他 provider 保持既有生命周期，
  直接调用新基类方法会抛出 `NotImplementedError`。该引用贯穿工具执行与 Gateway 请求租约，因此并发调用者共享同一作用域的恢复，而旧客户端迟来的释放或失败报告会让其替代者保持可用。
  当 AIO 丢失已提交命令的响应时，它报告未知结果而不是重新提交；在同一用户与线程的下一次独立调用中，它会复查运行时身份与端点，重新连接到健康的运行时或在确认丢失后获取替代者，
  并在无法验证存在可用运行时时于提交新命令之前返回可重试的延迟获取错误。Gateway 将延迟获取映射为 HTTP 503。与容器移除相重叠的调用仍可能收到该可重试错误；在时间预算内等待移除被确认则刻意留待后续处理。
  ([#8890])

- **视频生成：** 内置技能新增商业短片广告与多镜头拼接工作流。仅依赖标准库的
  `scripts/preflight.py` 在渲染前确定性地校验 6 段式卡点纯文本提示词：时间码连续、`@Image` 与
  参考列表的映射、按类型强制的字幕与口播预算（英文单词按 NFC 规范化的 Unicode 匹配、中文字符
  单独计数、行内括号表演提示与 `【caption】`/`<SFX>` 片段对计数透明、每个镜头必须有显式的
  `(music: ...)` 提示、并拒绝违禁词）。POSIX 的 `scripts/stitch.sh` 拼接两个或更多生成的片段：
  默认 normalize 模式用 ffprobe 检查每个输入，并经 FFmpeg 的 concat filter 重新编码，统一分辨率、
  样本宽高比、帧率、像素格式与 48 kHz 立体声音频（为无声片段合成裁剪后的静音），同时保留变形
  （anamorphic）显示宽高比；`--mode copy` 则保持无损的 concat demuxer 直通；输出替换是原子性的，
  已有文件能在失败时幸存。新增的 `templates/commercial-short-ad.md` 描述 Track A（单次生成的
  15 秒 9:16 广告）与 Track B（由并行 `generate.py` 调用加 `stitch.sh` 组装的多镜头 15-30 秒
  成片），包括经 `BYTEPLUS_AGENTPLAN_VIDEO_DURATION`/`MINIMAX_VIDEO_DURATION` 逐片段透传时长，
  以及 provider 特定的参考图片限制（MiniMax 只把第一张图转发为 `first_frame_image`，因此至多
  一个 `@Image`）。`SKILL.md` 指向该模板并列出新的辅助脚本，离线单元测试覆盖这两个脚本。([#8762])

- **前端：** 落地页围绕 DeerFlow 原创的编辑风格设计系统重建：以 Warm Alabaster 为画布、Deep
  Forest Pine 为唯一强调色，通过 `globals.css` 中的 `--df-*` token 实现（含完整的暗色模式变体，
  CTA 按钮固定使用 `--df-cta` 以满足 WCAG AA 对比度），自托管的 Newsreader、DM Sans 与
  JetBrains Mono webfont（附 OFL 声明），以及淡雅的点阵背景。首屏以交互式三层架构蓝图呈现
  agent harness——入口与触发器、线程隔离的 DeerFlow 运行时、插件执行平面——并提供可选择的流程
  走查（research、sandbox、IM bot），高亮每个流程用到的模块，中英文皆有。头部、两层编辑风格
  页脚、移动端导航、语言切换与主题开关构成共享的落地页外壳，docs 与 blog 页面复用该外壳并同步
  `lang` 属性；内容区块（sandbox、skills、案例研究、社区、最新动态）在同一套 token 上重新设计
  样式，头部加入公告横幅，GitHub stars 路由会校验并缓存其渲染的计数，落地页 E2E 与单元测试覆盖
  新的外壳、首屏与各区块。
  ([#8688])

- **项目：** 项目规则变更建议改为进入由所有者审核的队列，而不是直接生效。在 Projects →
  Instructions → Project memory 中，**Track as rule** 将一条事实标记为受管理；当抽取把后续变更
  关联到该受管规则、且 Gateway 能核实原始用户消息时，**Changes to review** 面板会并排展示当前
  规则与建议措辞，期间旧规则继续生效。所有者可以选择 **Replace rule**（附被引用决策的精确
  摘录）、在没有后继时选择 **Withdraw only**，或选择 **Ignore suggestion**；不确定的生效日期或
  替换内容留给所有者填写，隐藏或已删除的来源无法确认建议。记忆 API 在 `retained_rules` 旁边
  返回经来源核实的 `pending_rule_changes`（以 `next_proposals_offset` 分页），确认时在 lifecycle
  路由上携带卡片的 `proposal_id` 及其引用的消息与序列，而
  `DELETE /api/projects/{project_id}/memory/rule-proposals/{proposal_id}` 会持久忽略一条建议——
  同一来源被重新处理时，后续建议不会撤销该选择。抽取现在会把同一决策的改写说法保留待审，在
  重复的规则摘录之间把无关事实留在普通记忆中，允许独立的抽取在多轮之间支持同一条事实（包括
  大小写差异），并在普通记忆列表裁剪之后仍能收到为发起轮次核实的每条活跃规则的 ID 与文本；
  审核决定在工作集限制之下仍然保留。([#8862])

- **搜索：** DuckDuckGo 的 `web_search` 支持部署级的 `include_domains` 与 `exclude_domains` 工具
  选项，按 URL 主机与子域对返回结果做后置过滤，而不用 `site:` 操作符改写查询。过滤只会移除
  行——包含过滤可能返回零结果、排除优先于包含、没有补量请求，且 `max_results` 仍是上游计数
  而非新的本地切片——整页被滤净时返回成功的空信封，省略或空列表则保持现有行为；面向模型的
  参数与 DDG 图片搜索不变。每个列表至多接受 10 个域名，经 IDNA2008 与 UTS #46 映射规范化
  （`deerflow.community.search_filters.normalize_domain`），按精确主机或子域匹配，同时拒绝 IP
  字面量、凭据与操作符；共享模块现在也支撑 Serper 既有的过滤器，键名保持不变。([#8867])

- **网页抓取：** Tier 1 `web_fetch` 会在已下载的 HTML 上检测动态页面的盲区，而不是静默返回一个
  JS 壳式的空壳页面。仅依赖标准库的 `deerflow.community.fetch_signals` 解析器在几毫秒内检查原始
  文档与提取出的 Markdown，无需启动浏览器，识别 `js_required_shell`、`spa_empty_root`、
  `low_text_heavy_script`、`interactive_chart_or_canvas` 与 `embedded_iframes`，并过滤跟踪/
  广告/隐藏 iframe 与惰性的 `<template>`/`<noscript>` 子树，因此静态文章不会触发升级。当信号
  触发时，Jina 的 `web_fetch_tool` 会在 ToolMessage 上附加速记的升级说明与结构化的
  `deerflow_fetch_signals` artifact 元数据。该工具还新增可配置的 `max_chars` 输出上限（默认
  4096，无效值回退），与 crawl4ai 共享 `coerce_max_chars` 与 `truncate_markdown`，因此两个
  provider 以相同方式转换 Unicode 数字并以相同的说明截断。
  `skills/public/deep-research/SKILL.md` 记录了分级升级协议：宽泛的发现保持在并行
  `web_search`/`web_fetch` 上进行，只有当信号触发且问题依赖 JS 渲染的内容、或截断隐藏了目标
  数据时，才升级到交互式浏览器或 computer-use 工具。
  ([#8788])

- **项目：** 项目所有者可以保留项目记忆规则的已确认版本。新增的
  `PUT /api/projects/{project_id}/memory/{fact_id}/lifecycle` 接受 `operation: track`，在工作集
  裁剪掉一条已准入规则之后仍使其可寻址（可选 `effective_on`）；接受 `operation: retire`，以生效
  日期、来源线程、消息序列与该用户消息的精确引用来撤回或替换规则，完整替换还要提供
  `successor_fact_id` 或精确的 `successor_text` 摘录（两者都省略即纯撤回）。Gateway 会把已批准
  版本及其来源与工作集并存存放，允许后续决定为撤回附加后继规则并保留旧规则不可用的区间，并按
  日期查找回答 as-of 问题——“as of YYYY-MM-DD”、“截至 YYYY-MM-DD”、“YYYY-MM-DD 当时”——
  当前时态的查询使用当前 UTC 日。`GET /api/projects/{project_id}/memory` 报告 `retained_rules`——
  活跃、已撤回与已被取代的版本，含日期与记录的后继 ID，活跃版本在前，来源无法核实时文本为
  null——并以 `rules_limit`（1-100，默认 30）与 `next_rules_offset` 分页。新的 run 至多从一条
  版本链中选取两个不同的规则，对不可用的规则给出状态及可获取的撤回证据，并在要从其他规则取值
  之前停下；恢复的 run 会从 checkpoint 与澄清回复中找回所请求的日期，即使压缩已移除更早的问题。
  普通事实列表及其提升操作会排除已保留版本与大小写不敏感的副本，删除一个已保留 ID 会在同一事务
  中移除其副本。([#8817])

- **子智能体：** 显式的子智能体 `skills` 列表现在独立于主 agent 的技能列表生效。子智能体配置中的
  `resolve_subagent_skills()` 对其余情形保留旧语义——未设置则继承主 agent 的 `available_skills`，
  空列表则禁用技能——而非空列表会选择该子智能体自己可发现、可激活的技能，在子智能体加载与激活
  它们时仍受宿主技能授权约束。允许的技能文件会物化为一个隔离的沙箱技能视图，供子智能体的工具
  使用，包括启用时的 shell 命令。当有效技能视图一致时，`task` 子智能体复用主 agent 的沙箱；需要
  自己视图的受限子智能体会在其第一次沙箱工具调用时初始化一个延迟视图，并在获取失败或被取消时
  回滚。独立视图要求 provider 既能隔离技能文件，又能共享线程的 workspace、uploads 与 outputs：
  本地 file-tool 沙箱与带共享线程挂载的 AIO 满足条件，而 OpenSandbox、Boxd、E2B、veFaaS 等基于
  复制的 provider 会以沙箱工具错误直接失败（fail closed）。在这些基于复制的 provider 上，当两个
  agent 都使用默认共享技能目录、且主 agent 的显式 `skills` 列表产生相同的有效视图时，活跃的
  `task` 仍可共享主 agent 的沙箱；注入请求作用域 `skill_storage` 的内嵌宿主，以及带受限视图的
  持久 `batch_task` worker，则始终需要共享线程存储。无限制的主 agent 完全跳过委托投影。文档见
  `docs/guide/subagents.md`。
  ([#8760])

- **OpenSandbox：** `OpenSandboxProvider` 新增可选的 `sandbox.thread_workspace` 设置（`size`、
  `storage_class`、`claim_prefix`），把线程的 `/mnt/user-data`（workspace、uploads、outputs）
  放到一个名为 `<claim_prefix><sandbox id>` 的 PersistentVolumeClaim 上（默认前缀
  `deerflow-ws-`），而不是放在沙箱 pod 内，因此文件能在 pod 替换与 Gateway 重启后幸存。provider
  会在 claim 缺失时创建它（`ReadWriteOnce`，使用 `storage_class` 或集群默认值）且从不删除，因此
  请为清空后的 claim 规划清理任务。创建沙箱之前，它会终止任何仍在挂载该 claim 的更早远程实例
  （以 `deer_flow_workspace` 元数据标记）并等待至多 `ready_timeout`，因此崩溃的 Gateway 无法让
  这个单持有者的 RWO claim 一直被占用。删除上传会立即移除活跃沙箱中的副本，后续沙箱启动时会
  丢弃 Gateway 已不再持有的上传；删除线程会先清空该 claim，若做不到则失败（保留线程）。
  `SandboxProvider` 新增 `delete_thread_upload()` 与 `delete_thread_storage()` 钩子，删除会在
  宿主上记录，并由下一个远程实例在共享的 `deerflow.uploads.manager.upload_copy_lock` 下应用；
  无法删除自己副本的活跃远程实例会被退役而不是复用。该功能默认关闭，且仅适用于 Kubernetes 非
  池化沙箱：池化创建会被拒绝，名为 `user-data` 的 `BatchSandbox` 模板卷会被该 claim 替换。([#8781])

- **模型：** MiniMax 与 MiniMax CN 的 setup 向导预设提供 `MiniMax-M3.1-Flash`，受管的
  MiniMax-M3.1-Flash 模型档案声明视觉能力加必需思考（`thinking: "required"`、`dialect: "none"`、
  `history: "preserve"`）。该模型始终思考并拒绝 `thinking.type=disabled`，因此遵循 M2.7 的推理
  契约而非 M3 的可选契约。`backend/docs/CONFIGURATION.md` 将该模型与其他 MiniMax 示例并列列出。([#8728])

- **协调器：** 飞书私聊可以发起协调器任务。在同时具备协调器与通知 outbox 的部署上，向 p2p 聊天
  中已绑定的机器人发送 `/task start <objective>` 会创建任务并回复其 Task ID，Coordinator 在后台
  分派工作，聊天在运行期间保持可用；只有在该能力启用时此命令才保留给协调器，否则回退到某个已
  启用的技能。任务结束时，DeerFlow 会向原始私聊推送状态卡片，成功时还会推送可见的 worker 结果
  与已保存的 artifact——共用同一文件名的保存版本会分别投递，每个文件有各自的投递重试，机器人
  需要飞书的文件上传权限（空文件或超限文件仍可通过协调器 artifact API 获取）。任务会把当下实际
  的飞书 DM 绑定原样记录为 `channel_origin`（migration 0064，不出现在公开任务视图中），投递前会
  复查该绑定，因此断开或替换聊天绑定会使该任务停止后续投递，即使其执行被重新授权；飞书附件上传
  的传输失败则表现为可重试的投递失败。投递经由通知 outbox 的 SQL 数据库与渠道连接，且飞书通知
  偏好设置适用。
  ([#8607])

- **用量：** 子智能体批次条目的 token 计入线程与控制台用量。批次条目在任何 run 之外运行，因此
  基于 run 的视图从未看到它们的 token；线程 token 用量、控制台用量与控制台统计现在会把每个条目
  存储的用量——每次尝试的 token，按各模型自身的费率计价并采用配置的缓存命中价格——加入总量、
  按模型细分，对线程还会加入 `by_caller.subagent`。每个批次尝试按模型存储其 token 以及用量写入
  的时间，窗口以花费这些 token 的尝试来确定日期，因此手动重试或租约续期不再把更早的 token 挪到
  更晚的一天或窗口。新增计数字段 `total_batch_items`（窗口级）与 `batch_items`（每日）统计所含
  条目数，`runs` 仍只统计 run 数；当批次条目计数变化时，聊天头部会重新拉取线程用量，对没有
  continuation 的批次同样如此；用量页面会把只含批次条目用量的窗口视为非空。此变更之前存储的
  用量仍然计入，按条目当时的模型与旧时间戳。
  ([#8704])

- **模型：** NVIDIA NIM 以 `nvidia` 预设加入受管模型 provider：一个 OpenAI 兼容的 `ChatOpenAI`
  条目，指向 `https://integrate.api.nvidia.com/v1`（或自托管 NIM 的 base URL），使用
  `NVIDIA_API_KEY` 认证，默认模型为具备视觉能力的 `nvidia/nemotron-3.5-super-vl-120b-a12b`，并
  带有 `request_timeout: 600.0`、`max_retries: 2`、`max_tokens: 8192` 与 `temperature: 0.7` 默认
  值。setup 向导现在接受该端点提供的任意精确模型 ID，而不仅限于预设条目，并为默认模型推断视觉
  支持；写入的 provider 配置会在其他 provider 凭据旁记录 `NVIDIA_API_KEY`。
  ([#8708])

- **BytePlus Agent Plan：** BytePlus Agent Plan 作为覆盖 LLM、图片与视频生成的单一密钥 provider
  加入。`video-generation` 技能新增 `byteplus_agentplan` provider 以支持 Seedance 2.5（默认
  `dreamina-seedance-2.5`，另有 `-flash` 变体）：参考图片以 `role: "reference_image"` 数据 URL
  转发，原生音频默认开启（`BYTEPLUS_AGENTPLAN_GENERATE_AUDIO`），模型/分辨率/时长可通过
  `BYTEPLUS_AGENTPLAN_VIDEO_MODEL`、`..._RESOLUTION` 与 `..._DURATION` 覆盖，下载强制同源
  重定向，默认信任 BytePlus TOS 存储域名，额外域名经 `BYTEPLUS_AGENTPLAN_VIDEO_DOWNLOAD_HOSTS`
  配置；HTTP 403 拒绝会说明哪些套餐档位包含视频以及可在何处升级。`image-generation` 技能以同一
  provider 支持 Seedream（默认 `dola-seedream-5.0-pro`，另有 `5.5`、`5.0-flash`；可通过
  `BYTEPLUS_AGENTPLAN_IMAGE_MODEL` 与 `..._IMAGE_SIZE` 覆盖，宽高比映射为套餐尺寸），支持 JSON
  参考图片与写入前解码校验；同一 `BYTEPLUS_AGENTPLAN_API_KEY` 也驱动 `ppt-generation` 的幻灯片
  渲染。模型侧，`byteplus-agent-plan` 加入 `managed_model_providers.py`，使用 Ark Agent Plan
  端点（`https://ark.ap-southeast.bytepluses.com/api/plan/v3`），提供含六个模型的
  Dola-Seed/DeepSeek/Seed 目录，每个模型带视觉能力与 `extra_body` 思考预设；setup 向导提供
  BytePlus Agent Plan 选项，只有在显式选择加入时才把 `BYTEPLUS_AGENTPLAN_API_KEY` 转发进
  `sandbox.environment`，因为该密钥会暴露给每一个启用命令的沙箱 run。
  ([#8701])

- **沙箱：** run 的 `error` 事件在 `message` 与 `name` 之外还携带结构化的错误详情。当失败的异常
  暴露出 `details` 字典时，事件会包含其中的字符串 `code`，并在存在时附带 `retryable` 与有限的
  `retry_after_seconds`——布尔值、NaN 与无穷大会被省略，因为裸的非有限 token 会破坏 LangGraph
  SDK 的事件帧解析——而没有字符串 code 的错误保持旧的形态。`SandboxCapacityExceededError` 以
  `SANDBOX_CAPACITY_EXCEEDED` 并附带重试提示的形式到达，网页 UI 会显示中性的 “Sandboxes are
  temporarily unavailable. Please try again shortly.” toast，而不是 provider 的原始文本——选择
  这一措辞，是因为 provider 的容量存储在初始化或关闭期间也会触发同一错误。文档见
  `backend/docs/API.md`。
  ([#8697])

- **调度器：** 定时任务可以委托给子智能体。定时任务创建与更新 API 上的 `subagent_enabled` 标志
  （默认 `false`）让任务的自动运行与手动试运行加入委托，并持久化在任务上（migration 0063）；
  PATCH 省略或传 `null` 会保留该设置。开启委托的 run 会在 Gateway 到 worker 的路径上于 run 上下文
  中携带 `subagent_enabled`，包括重启后恢复的排队批次，同时 agent 白名单与运行时容量限制仍然
  适用。无人值守指引也会以普通与持久两种形态随委托传递：原生子智能体通过
  `RunInteractionPolicy.apply_to_subagent` 继承无人值守策略的澄清禁令与被禁用工具，包括持久批次
  在重启后恢复的情形；当 run 缺少后续跟进权限时，`batch_task` 工具会对模型隐藏其 `continuation`
  参数（`restrict_batch_continuation`），而不是事后才拒绝。
  ([#8598])

- **运行时：** 排队中的 Web 消息可以携带文件附件。`POST
  /api/threads/{thread_id}/runs/{run_id}/inputs` 接受 multipart 表单数据，JSON 放在 `input` 部分、
  每个文件各占一个 `files` 部分——`mode` 必须为 `queue`，有文件时文本可以为空，且适用上传限制与
  线程写权限——同时输入回执与 `GET /api/threads/{thread_id}/inputs` 会显示每个附件的名称和大小。
  上传内容先暂存在线程隐藏的 `.queued-uploads` 目录下、沙箱视图之外，只有当排队消息的 run 开始
  时才对 Agent 可读：发布时把每个暂存副本链接进线程的 uploads，文件名空闲则使用请求的文件名，
  否则选取下一个可用名称，并记住该选择，因此发布重试会沿用同一名称。输入在文件发布完成之前保持
  dispatching 状态；如果 run 在发布开始前停止，或发布在 Agent 收到消息之前失败，同一输入可以在
  不重新上传的情况下被移除或重试，而不确定的分发或发布结果会复用已接受的 run，而不是把消息应用
  两次。启动时 Gateway 会清理超过 24 小时的废弃暂存目录。没有线程数据挂载的远程沙箱需要
  Python 3 才能发布排队附件并调和部分传输；nginx 配置为 inputs 端点设置了 101M 请求体上限，使
  multipart 封装能与 100 MiB 附件预算并存。
  ([#8487])

- **沙箱：** OpenSandbox 接受 `overflow_policy: reject`，把 `replicas` 变为进程本地的硬上限。默认的
  `wait` 保留旧的软上限，由于未实现多进程发现，该软上限可能超出命名空间的 ResourceQuota；使用
  `reject` 时，provider 会统计活跃沙箱、预热池与进行中的创建预留，当池已满且没有可驱逐的预热
  沙箱时，会在调用 SDK 之前抛出 `SandboxCapacityExceededError`，并附带 30 秒重试提示。失败的
  创建会释放其预留。`burst` 仍仅限 E2B：OpenSandbox 记录警告并保持软上限。只有当单个 Gateway
  进程独占该 provider 且 `replicas` 与其容量匹配时，才应对配额加以保护。
  ([#8639])

- **沙箱：** AIO Kubernetes Provisioner 现在按可配置的资源为每个新沙箱 Pod 的容器设定规格，取代
  硬编码的 `cpu` 100m/1000m、`memory` 256Mi/1Gi 和 `ephemeral-storage` 500Mi/500Mi。可在 Helm
  values 中设置 `provisioner.sandboxResources`（未知的资源名会在 chart 渲染时被拒绝），或在独立
  Provisioner 上设置 `SANDBOX_CPU_REQUEST`/`SANDBOX_CPU_LIMIT`、
  `SANDBOX_MEMORY_REQUEST`/`SANDBOX_MEMORY_LIMIT` 和
  `SANDBOX_EPHEMERAL_STORAGE_REQUEST`/`SANDBOX_EPHEMERAL_STORAGE_LIMIT` 环境变量；启动时会
  校验每个数量值，并拒绝高于其 limit 的 request。单独的 `provisioner.resources` Helm 值仍用于
  设定 Provisioner 容器自身的规格。
  ([#8575])

- **协调器：** Coordinator 任务的分解是原子性的。以 `"coordinator": true` 创建任务会在默认模型上
  启动一次规划运行，带两个工具——`inspect_task` 读取根任务与近期子任务状态，
  `submit_task_decision` 按依赖顺序提交至多 8 个子任务——并在每次模型调用前对用户文本应用已配置
  的 PII 脱敏；出现瞬态 provider 错误或格式错误的工具调用后，规划步骤会重试一次。Gateway 在与
  取消相同的树锁下，把接受的决策绑定到规划器的运行、根修订版本与所覆盖的输入序列，一并记录
  子任务 ID 与 worker 分配（重试会复用它们，决策变更则冲突），在 prerequisite 成功后放行排队中的
  子任务，把可见的 prerequisite 回复文本冻结进依赖 worker 的输入，并把不成功的 prerequisite 的
  依赖方结算为失败。规划出的子任务继承根任务保存的运行设置并共享其可撤销授权；重启后 Gateway
  会从已保存的决策继续，或重试在提交前被中断的规划器（migration 0061）。
  ([#8558])

- **veFaaS 沙箱：** 新增可选的生命周期控制：从基础 `snapshot_id` 启动；暂停空闲沙箱
  （`pause_on_idle`、`auto_pause`）并自动发现恢复时机；空闲时创建与恢复线程作用域的快照
  （`snapshot_on_idle`、`snapshot_type`、`snapshot_retention_days`、`max_snapshots_per_sandbox`）
  并按保留策略修剪；以及异步镜像预缓存（`precache_images`、`precache_on_startup`）。投机预热
  （`sandbox.prewarm: true`）现在也适用于 veFaaS provider，让沙箱创建与首轮模型对话重叠进行。
  恢复快照会保留其工作区与输出，同时刷新 `/mnt/skills` 与宿主的 `uploads/`。
  ([#8513])

- **MCP：** `mcp_agent_auth` 绑定可以声明 `grants: runtime`：`config.yaml` 只保留 server、agent 与
  OAuth client，管理员通过 `/api/mcp/agent-auth` 维护 owners 与已批准的定义摘要，数据存入
  `agent_storage` 后端（`mcp_agent_grants`，migration 0062）。变更无需重启 Gateway 即可生效：
  运行准入读取当前 grant，每个受保护的调用都会复查 owners，因此移除一个 owner 会使下一次调用
  被拒，移除一个摘要会阻止新运行，而已准入的运行保留其定义。grant 会记录其获批时对应的
  agent、server、destination 与 OAuth client，并把 `approval` 报告为 `current`、`stale`、`none`、
  `config` 或 `retired`；不再匹配的 grant 不放行任何人，其 owners 保持占用直到被替换或删除，
  没有 grant 的 runtime 绑定同样不放行任何人。`grants: config`（默认值）行为不变。
  ([#8512])

- **crawl4ai：** `web_fetch` 支持可选的 `max_chars` 输出上限（默认 4096）。页面在达到上限被截断时，
  结尾会附上一条说明，给出已保留长度与总长度。([#8553])


- **协调器：** Worker 任务创建接受可选的 `run` 对象，含 `recursion_limit`、`thinking_enabled` 与
  `is_plan_mode`，持久化在任务上（migration 0060，`coord_tasks.run_settings`），并应用于每一次
  准入的运行——包括后续消息、审批响应与重启恢复——取代固定的 `subagent_enabled: true` 上下文。
  每次准入都会把请求的 recursion limit 限制在 Gateway 当前的 `max_recursion_limit` 之内；任务
  视图在 `task.run_settings` 中展示这些设置，复用创建请求 ID 但设置已变化时返回 HTTP 409。
  ([#8540])

- **沙箱：** 新增 BytePlus veFaaS 云沙箱 provider。每个线程沙箱运行在 BytePlus Function Service
  Cloud Sandbox 上：OpenAPI v4 控制平面直接用 `httpx` 完成 SigV4 签名（不依赖云 SDK），数据平面
  经 Sandbox App 的统一接入域名复用 `AioSandbox`。该 provider 声明支持按 agent 的技能隔离，使用
  分阶段投影的 `tar.gz` 技能文件，支持可选的 scope 级 TOS 挂载或释放时自动镜像输出，并在采用
  回收实例前校验 bootstrap 已完成，因此绝不会发放仍在拆除中的实例。在 `sandbox.vefaas` 下配置；
  参见 provider README。
  ([#8449])

- **子智能体：** 新增只读的运维脚本 `backend/scripts/subagent_history_inventory.py`，在文件型
  SQLite 数据库中盘点父对话的子 `task()` checkpoint 历史：按 `checkpoint_ns` 列出执行与父运行
  标识，以及 checkpoint 与 write 行数；读取在单个 SQLite 快照内完成，并发的 WAL 提交不会将其
  拆散，且不加载 payload。文档见 subagents 指南的 “Inspect one thread's child history” 一节。
  ([#8520])

- **认证：** 个人访问令牌在 `/api/agents` 上新增 `agents:read`/`agents:write`，在
  `/api/scheduled-tasks` 子树上新增仅 PAT 可用的 `schedules:read`/`schedules:write`，并在
  `/api/subagents` 上新增 `subagents:read`/`subagents:write`，部署流水线无需密码会话即可管理
  agent、调度与受管子智能体配置。`GET /api/v1/auth/me` 接受任意 PAT，自动化可以据此确认自己的
  账号。调度任务路由保留原有的 `threads:*`/`runs:create` 检查，受管子智能体的写操作只接受持有
  `subagents:write` 的管理员令牌；其余所有管理员路由仍然拒绝 PAT。
  ([#8514])

- **任务接续：** `history_search` 接受 `order: "latest"`，从最新开始检索：活跃消息按从新到旧排列，
  随后是从按 checkpoint 顺序可达的最新批次开始的归档来源。默认的相关性排序可能把一条较新的
  修正埋在更早的草稿之后，并推出 8 条结果上限之外；`order` 默认为 `"relevance"`，既有调用行为
  不变。
  ([#8506])

- **协调器：** 受管任务可在 Gateway 重启与授权变更后恢复。分发时保存任务作用域的 Worker grant
  （24 小时后过期），Gateway 在每次宿主操作时依据所有者的账号、会话与权限重新校验该 grant，
  并可从发送者的渠道连接为已认证的 IM 适配器签发 grant。Gateway 在启动时及周期性地调和未关闭
  的任务：观察存活的 Run，从已提交的终态证据记录结果，用原始幂等键重试被冻结的准入，并从挂起
  的检查点恢复因停机中断的 Run，或依据持久化结果将其结算。当 grant 或权限不再覆盖该工作时，
  任务视图报告 `authorization_required`；已接受的任务创建与输入会重放到其原始回执。
  Migration 0059。
  ([#8439])

- **setup：** setup 向导新增 Rapid-MLX——面向 Apple Silicon 的免密钥 OpenAI 兼容本地推理
  provider。选择 **Rapid-MLX（本地）** 后可接受或修改默认的 `http://127.0.0.1:8000/v1` 端点，
  需要填写 `GET /v1/models` 返回的准确模型 ID，并写入非机密的 `api_key: not-required` 占位值，
  而不是提示输入密钥。任何自带 `base_url` 的 provider 条目现在都会提示填写，不再仅限
  OpenRouter 与 vLLM。
  ([#8476])

- **智能体团队：** agent-teams 扩展可以把团队状态与不可变的文件字节保存在 PostgreSQL 中：设置
  `storage_url`（以及可选的 `storage_schema`，默认 `agent_teams`）替代 SQLite 的 `storage_path`。
  会话级 advisory lock 保证每个 database/schema 只有一个活跃的 Gateway，并在该连接上串行化存储
  事务，使 owner 团队数与文件字节配额检查在并发请求之间保持原子；失去存储所有权或连接会使
  worker 排空并需要重启 Gateway，之后通过 **Manage → Reconnect** 对保留的作业进行调和。
  ([#8325])

- **技能：** 嵌入式宿主可以注入请求作用域的技能存储，而不必依赖用户作用域的默认实现。
  `SkillActivationMiddleware` 接受可选的 `skill_storage`，注入的实例在技能发现、斜杠激活、技能
  读取规范化以及由 lead 负责的沙箱投影之间共享（`assemble_lead_agent` 也增加了同样的参数）。
  该存储的容器根目录必须与 `app_config.skills.container_path` 一致，并在组装时校验；即使注入的
  存储不是用户作用域，投影 provider 也可以把线程的技能视图放在运行用户的路径下。
  ([#8235])

- **MCP：** 远程 MCP 服务器支持按用户的浏览器授权。运维者通过 `extensions_config.json` 中的
  `user_oauth` 块为 Streamable HTTP 服务器启用该能力（授权码模式 + S256 PKCE；要求 HTTPS，
  loopback 回调除外），每个用户在 **能力中心 → 工具与集成 → 我的 MCP 连接** 下连接自己的账号；
  之后的浏览与调用都使用用户的上游权限，断开连接在下一次分发前生效，包括跨 Gateway 主机的
  情况。前台 lead-agent 对话支持这些连接；子智能体、调度运行与 IM 保留现有的凭证模式，运维者
  移除服务器的配置后，已保存的 grant 可以被清除。Migration 0058；要求 SQLite 或 PostgreSQL
  以及 credentials key。
  ([#8425])

- **扩展：** 新增 `deerflow-extension-run-postmortem` 示例，仅使用公共扩展 API
  （`CompletedRunEvidenceReader`、请求作用域的可见性 reader 与快照 owner 绑定），把一次已封存
  运行的证据转化为结论、异常列表、有界时间线以及可分享的 Markdown 复盘报告。部分封存、未解释
  的短读与被宿主截断的 payload 会以 `evidence_incomplete`/`evidence_truncated` 异常与注意事项
  呈现，而不是悄悄缩小报告。已列入前端扩展目录。
  ([#8411])

- **OpenSandbox：** OpenSandbox provider 支持 SDK 1.x（`opensandbox>=1.1.0,<2.0.0`；lock 从
  0.1.15 → 1.2.1）。SDK 0.1.x 在经由 server proxy 路由的 execd 调用（`use_server_proxy: true`）
  上省略了 `OPEN-SANDBOX-API-KEY`；从 1.1.0 起，SDK 在代理模式下会附带该密钥，直连模式仍然
  从不附带。provider 发起的每个 SDK 调用在 1.x 中都保持原有签名。
  ([#8403])

- **语音输入：** composer 的语音听写现在经由运维者配置的 STT 服务转写，而不是浏览器 Web Speech
  API。新增可选的 `voice_input:` 配置块（OpenAI 兼容的 `base_url`、`model`、可选的 `api_key` 与
  ISO-639-1 `language`，以及 `max_audio_bytes`、`max_duration_seconds`、`timeout_seconds`），
  带来需要认证的 `POST /api/voice-input/transcribe` 路由：它把录音流式发给 provider，限制上传
  与 provider 响应的大小，且从不暴露 provider 的 URL、密钥或响应体。nginx 以 25 MB 请求体上限
  转发音频，features API 公布这些上限，composer 据此在限制内录音。未配置该块时麦克风保持隐藏。
  ([#8286])

- **协调器：** 任务可以运行在受管的 worker 线程上。在 SQL 支持的安装上，
  `POST /api/coordination/tasks` 会分发一个任务（可选地属于某个项目），重放请求会复用同一个
  worker；发送到 worker 线程的后续消息进入可轮询的收件箱排队
  （`GET /api/coordination/tasks/{task_id}/inputs`）。Gateway 在每次准入前冻结该轮并锁定任务树，
  因此未处理的输入会在当前运行停止后执行。完成的任务在现有归档预算内以 SHA-256 哈希记录展示过
  的文件，并在 `GET .../artifacts` 列出；携带 `expected_revision` 的 `POST .../cancel` 返回
  HTTP 202 `cancelling`，确认在后台继续。任务、冻结的输入、原生 run ID 与 artifact 内容都能在
  Gateway 重启后保留。Migration 0057。
  ([#8387])

- **Helm：** `image.gatewayTag`、`image.frontendTag` 与 `image.provisionerTag` 可针对单个镜像
  覆盖 `image.tag`，默认为空，因此在某次发布之上重建的后端不再强迫重新打 tag 的 frontend 与
  provisioner 副本。非字符串的 tag 会使渲染失败并提示使用 `--set-string`；该检查用 `typeIs`
  实现，因此父 chart 对未加引号的数字传入的 `json.Number`（`7.0` 渲染成 `7`）同样会被拒绝。
  ([#8337])

- **协调器：** 新增持久化的任务协调仓库（`deerflow.persistence.coordination`），保存工作单元及其
  有序的后续输入，独立于 Thread 与 Run ID，因此即使后续执行迁移到不同的 agent 或线程，工作身份
  依然保留。创建与输入提交按请求 ID 去重（复用同一 ID 但内容变化会冲突），输入使用连续的
  序列号，依赖关系不可变，取消会在一个事务中标记未关闭的子树并推进执行 epoch。同一任务树内的
  变更会锁定其根；宿主准入、运行控制与 artifact 授权仍由执行集成负责。
  ([#8346])

- **沙箱：** 新增 boxd provider（`deerflow.community.boxd_sandbox:BoxdSandboxProvider`）：每个
  user/thread 作用域运行在一台隔离的 boxd 机器中，新机器在发放前会先接收该线程的文件与技能，
  释放时把输出镜像回线程存储，释放后的机器在共享预热池中等待。boxd SDK 以可选的
  `deerflow-harness[boxd]` extra 提供。
  ([#8314])

- **搜索：** 新增 DeepSeek `web_search` provider
  （`deerflow.community.deepseek.tools:web_search_tool`），它调用 Chat Completions 并使用服务端
  的 `deepseek_web_search` 工具。`DEEPSEEK_API_KEY` 用于认证，`thinking: true` 启用 DeepSeek 的
  多步思考搜索，独立于主模型（默认模型 `deepseek-flash`）。结果按共享的公开 URL 策略去重，答案
  引用的来源排在最前，保留的来源若具备有效引用范围，会携带响应局部的 `source_id`，并有顶层的
  `citations` 列表把每个 `excerpt` 与其 `source_ids` 配对。
  ([#8299])

- **acp：** Pi 以 `acp_agents.pi` 加入外部编码智能体，通过社区 `pi-acp` 适配器运行
  （`command: pi-acp`，或用 `npx` 加 `args: ["-y", "pi-acp"]` 按需拉取）。它需要 Node.js 22+、
  pi 0.81.0+，两个包都在 Gateway 的 PATH 上，且为运行 Gateway 的用户配置好 pi 的 provider
  凭证；缺少二进制时现在会返回 Pi 专属的安装指引。
  ([#8293])

- **扩展：** 从已认证浏览器会话发起的 workflow 可以选择在 Gateway 重启后进行无人值守恢复。发起时
  会把会话的权限上限捕获为 workflow 记录上一个有界、可撤销的 grant，新增的 `agent_runs_restore`
  宿主能力（`restore_delegated_authority`，agent-run 句柄上的 `capture_authority`）经由既有的
  journal-replay 路径恢复可恢复的记录，无需重新登录。扩展提供的校验器在每次操作时重新检查过期
  与撤销，每次操作还会复查账号停用状态，而 `token_version` 并不反映这一点。仅限单 Gateway 的
  SQLite 存储；集群存储与不确定的准入仍走手动路径。
  ([#8289])

- **OpenSandbox：** `sandbox.resource` 与 `sandbox.resource_requests` 以 Kubernetes quantity 映射
  的形式（`{cpu: "2", memory: 4Gi}`）设置每个沙箱的 limits 与 requests，并转发给
  `SandboxSync.create()`。此前每个沙箱都拿到 SDK 默认的 1 CPU / 2Gi 和 server 的默认 requests，
  因此重负载无法申请更多，配额紧张的集群也无法申请更少。只有 Kubernetes 运行时会应用
  requests（省略的 request 默认取其 limit，包括未设置 `resource` 时的 SDK 默认值）；空白的名字
  或数量，以及零、负数或非有限数值会在 provider 启动时报错。
  ([#8305])

- **Artifact：** 在 Markdown Artifact 或其源码编辑器中选择文本会打开选区工具栏。**添加到对话**
  把这段内容附加到主 composer，**在侧边对话中提问** 把它连同文件路径与源码行区间引用进侧边
  对话，发送前可以叠加多条引用。对可写的输出文件，**重写选区** 在侧边对话中执行修改，
  **应用到草稿** 在经过一步确认后精确替换所选的源码区间——在通过既有修订检查显式保存之前，
  不会有任何内容写入文件。待处理的重写在面板切换后保留，但会被草稿或修订变化、新运行、对话
  切换或引用清空取消。选区最多支持 12,000 字符；渲染后的选区只有在其精确源码区间可验证时才可
  重写，二进制预览不提供文本选区。
  ([#8212])

- **子智能体：** `subagent_runtime.checkpoint_enabled`（默认 `false`）在持久化的父图之下为普通的
  `task` 委派保存 checkpoint 历史，与父图同属一个 SQLite 数据库。每个子执行都以
  `deerflow_subagent_execution_id` 与 `deerflow_subagent_name` 元数据，以及可用时的
  `deerflow_parent_run_id` 与 `deerflow_subagent_tool_call_id`，记录一个独立的非根命名空间，
  同时子消息不进入父对话记录。`full` 与 `delta` 两种 checkpoint 模式都可用；嵌套的子子智能体
  分发与 `batch_task` 条目不会记录。这些历史仅作为证据——没有恢复 UI——也不在检查点保留策略
  覆盖范围内，因此目前删除该对话是回收空间的唯一办法。更改后需重启 Gateway。
  ([#8265])

- **前端：** 发送消息后，用户的回合会固定在视口顶部（类似 ChatGPT 的做法）：流式回复在阅读
  位置下方向下生长，而不是视口不断追着底部滚动。虚拟列表会撑出一个有弹性的尾部占位，让最后
  一行真正到达顶部；占位随回复增长而收缩，在运行结束时收起。向下滚动或点击滚动到底部按钮会
  重新锁定跟随底部；历史分页、对话切换与重新生成不在此列。
  ([#8261])

- **MCP：** 部署级 HTTP MCP 服务器可以要求按 agent 的凭证，管理员向已批准的自定义 agent 授予
  OAuth `client_credentials` 服务账号。在服务器上设置 `agent_auth: true` 后，工具发现仍走静态
  请求头，但每次工具调用都需要 grant——默认 Lead、bootstrap 运行以及没有匹配 grant 的 owner
  都无法调用其工具，个人 MCP 连接也无法启用该模式。grant 保存在运维者掌控的 `config.yaml` 的
  `mcp_agent_auth` 下，并固定已批准 agent 定义与 SOUL 文本的 SHA-256 摘要，因此修改任一内容
  都会使准入失效，直到重新批准。持久化子智能体批次与后台 MCP 任务只保存非机密的绑定与定义
  引用，并在目标的 transport 或 URL 变化时拒绝；每次调用都会复查现存的 grant，缺少 grant 时
  绝不回退到用户或服务器凭证。
  ([#8242])

- **分享：** 分享操作现在创建对话的可撤销只读快照，而不是复制收件人无法打开的私有工作区 URL。
  公开的 `/share/{token}` 页面无需登录即可读取冻结的快照——支持文本、Markdown、CSV/TSV、图片、
  PDF 与静态 HTML（无脚本、无网络）——对话记录加上复制的 artifact 字节存储在
  SQLite/PostgreSQL 中，以随机 capability token 的哈希保护（migration `0055_thread_shares`）。
  来源编辑无法改变已存在的分享；撤销、过期与来源删除会阻止后续读取，owner 可以撤销已过期的
  链接以删除存储的快照数据。已登录的访客可以选择 **在我的工作区中继续**，在自己的权限下导入
  独立的历史与文件。
  ([#8211])

- **前端：** 消息列表挂载了滚动到底部按钮。`ConversationScrollButton` 组件早已存在却从未被
  挂载，因此向上滚动的对话无法回到最新消息；现在它位于 Conversation 容器中，可访问名称来自
  新的 `common.scrollToBottom` 本地化键，并被抬升到子智能体卡片包装层的堆叠上下文之上，这样
  卡片滚动到该控件下方也无法截获其点击。
  ([#8205])

- **目标：** IM 渠道新增 `/goal from-chat [hint]`，它根据近期对话内容归纳当前目标，而不是把
  命令文本当作字面目标。`POST /api/threads/{thread_id}/goal/from-chat` 从对话摘要与近期达成
  一致的轮次中综合出目标，保留已同意的约束与停止条件；当对话正忙、有工具审批或人工输入请求
  待处理、或上下文太少时拒绝执行，并返回结构化的
  `no_context`/`unclear`/`synthesis_failed` 结果，由各渠道映射为本地化的回复。保存时会固定
  综合过程读取的 checkpoint head，因此在综合期间写入的目标会返回 `409 goal_changed` 而不是被
  悄悄覆盖；在发送任何上下文之前，会对部署默认模型执行模型使用授权；保存的目标会作为该轮
  最后一条消息发布，让每个渠道都能看到。TUI 会说明尚不支持 from-chat；网页输入框仍按字面
  处理。
  ([#8200])

- **记忆：** DeerMem 的 hybrid-v1 驱逐策略支持按类别选择性启用容量预留。
  `eviction_reserved_categories`（默认 `['correction']`，保持现有行为）为受保护类别保留空间，
  使核心的用户画像事实不会随着高置信度对话上下文的积累而被挤出记忆；
  `eviction_decay_exempt_categories` 把某个类别的 fact 排除在衰减之外。
  ([#8194])

- **搜索：** 工作区搜索可以找到对话并跳转到匹配的消息。侧边栏搜索（Cmd/Ctrl+K）开箱即支持
  匹配对话标题——`POST /api/threads/search` 接受可选的 `query`，按去除首尾空白、不区分大小写
  的字面方式匹配标题——并通过 `POST /api/search` 匹配可见的用户与 assistant 消息文本（包括
  代码），后者要求 `threads:read`、`runs:read` 以及打包的 `workspace-search` 扩展 provider。
  结果展示匹配的摘录；选中一条消息会打开其历史上下文，支持向前/向后导航和“返回最新消息”
  按钮。provider 的首次搜索会回填既有历史并报告索引进度。
  ([#8032])

- **OpenSandbox：** 新增可选的 `sandbox.secure_access` 选项（默认 `false`），会转发给
  `SandboxSync.create`，使 OpenSandbox 在入口网关与 server proxy 上要求每个沙箱独立的
  endpoint token；SDK 把返回的 endpoint 请求头附加到 execd 与文件请求上，因此 DeerFlow 自身
  不持有 token。非布尔值会在 provider 启动时被拒绝，因此写成字符串的 `"false"` 无法悄悄启用它。
  ([#8162])

- **任务工具：** 委派校验现在作为只读预检在任何副作用之前运行：`context_mode`、宿主 Bash 策略
  与 `subagent_type` 策略检查发生在工具组装、executor 创建或后台任务注册之前，子智能体目录
  只有在这些守卫通过后才会解析。被拒绝的委派返回 `status='failed'` 且状态不变，调用方可以用
  修正后的参数重试同一调用。
  ([#8120])

- **前端：** 文件附件可以从失败中恢复，artifact 展示也有所改进。附件会显示每个文件的 ready、
  uploading、uploaded、failed 与 cancelled 状态；上传失败时保留错误详情，可以重试或移除，且
  不丢失草稿或已上传的文件。已发送的附件在右侧 artifact 面板中打开，单文件下载展示准备与重试
  反馈且不重复请求，公开 Showcase 文件保留其独立查看器。新增可选的
  `deerflow-extension-office-preview` 包，通过 `artifactPreviews` 浏览器贡献点提供只读的 XLSX、
  DOCX 与 PPTX 阅读器，支持搜索、工作表/页面导航、Word 大纲与 PowerPoint 缩略图；它需要
  运维者安装，仅凭目录条目不会启用。
  ([#8009])

- **摘要：** 内置压缩提示现在会引导摘要器保留仍在生效的用户需求、原样的批准用语、行动条件以及
  明确的修改要求。显式配置的 `summarization.summary_prompt` 仍然优先生效。
  提示词现在还要求在每一条保留的决策、偏好与建议旁边给出内联来源，使 `[tool result] Recommended B` 与其
  后的 `[user message] Chose B` 保持区分，把助手建议标记为 `[assistant]`，并在来源缺失或仅继承自更早摘要
  时使用 `[source unclear]`；这些标签在反复压缩之后仍然幸存，且描述的是对话历史而非授权。
  ([#8114], [#9409])


- **沙箱：** 对上传文件与工作区文件的短区间 `read_file` 调用，在结果包含 1–40 行且带行号视图
  未超出输出预算时，会显示源码行号。([#8109])


- **项目：** 新增面向所有者的项目记忆，支持自动提取、删除与移入指令等控制。项目事实与用户事实
  共用 DeerMem 的提取调用，但彼此隔离。新进入文档架的文档默认会尽力生成摘要。([#8117])


- **HITL：** 新增可选的 Ask、Auto、Full 三档工具权限模式，与推理模式相互独立。Auto 使用现有模型
  配置发起一次独立的、不携带工具的审查调用；不确定或高风险的操作仍需人工确认。审批卡片展示完整
  参数，支持批准、拒绝、编辑，以及可在聊天中授予并可撤销的精确操作授权。根运行的审批通过检查点
  持久化，重启后依然有效；交互式子智能体通过所有者专属通道等待审批，支持取消与过期。部署强制规则
  与账号权限在所有模式下均生效。个人/平台 MCP 连接、策略与参数会绑定到审批。默认关闭；参见配置
  指南。`config_version` 66。 ([#7979])

- **HITL：** 可选的 Ask、Auto 与 Full 三档工具权限模式，独立于推理模式。Auto 使用现有模型配置
  发起一次独立的、不携带工具的审查调用；不确定或高风险的操作需要人工确认。审批卡片展示完整
  参数，支持批准、拒绝、编辑，以及可在聊天中授予并可撤销的精确操作授权。根运行的审批通过
  检查点持久化，重启后依然有效；交互式子智能体通过所有者专属通道等待审批，支持取消与过期。
  强制部署规则与账号权限在所有模式下均生效。默认关闭；`config_version` 66。
  ([#8033])

- **基准测试：** 新增离线基准，将记忆与项目上下文进行对比（属于 #7884 的一部分）。
  `scripts/benchmark/context_memory_comparison` 启动一个一次性的进程内 Gateway（使用 SQLite），
  通过真实 API 创建项目、文档架文档、对话与记忆，并在 DeerMem 返回脚本化抽取响应时记录固定
  模型收到的消息。报告检查项目作用域隔离（包括一个因作用域被拒绝的 fact）、在原始对话与全新
  对照对话中的替换与删除可见性，以及实际请求中 `<memory>`、`<project>` 与 `<documents>` 块的
  每轮 token 估算；任何行为检查失败时退出码为 1。
  ([#8058])

- **扩展：** 扩展详情展示包自带的用法说明。插件列表携带每个包的 `model_tools` 及其在
  `deerflow-extension.json` 中声明的文档，能力中心详情视图渲染使用步骤与可选的文档链接；已安装
  副本优先于生成的内置快照。有文档且注册成功的后端扩展会获得不含浏览器模块的纯运行时描述符，
  启动链接要求实际启用的 `pluginPages` 注册。
  ([#8031])

- **知识库：** WeKnora 检索扩展提供可选的共享只读访问，已认证用户即可使用，无需维护逐用户的
  允许列表。精确到用户的允许列表仍是默认行为；共享访问要求匹配经宿主验证的身份，且不授予任何
  管理权限。([#7944])


- **社区工具：** 新增 SpecStream `web_search` 与 `web_fetch` provider。搜索返回排序后的结果，
  当各来源给出一致答案时附带直接答案；抓取以 Markdown 形式返回页面或文档。([#7968])


- **子智能体：** 后台批次可声明条目前置关系，并可登记一次主 Agent 接续，在批次结束后完成
  用户已要求的汇总或交付。接续保留持久化启动记录、取消和授权检查；启用 Goal 时仍由 Goal 负责续跑。([#7839])


- **扩展：** agent-teams 扩展支持带版本的团队文件交接。执行团队请求的成员可以对
  `/mnt/user-data/outputs/` 下的文件调用 `register_team_artifact`，生成不可变的 `artifact_id`
  与数字 `version`，宿主只会在产生该结果的请求成功结束后才捕获其字节；已保存的版本通过
  `send_member` 的 `artifacts` 参数附加到另一个成员的任务，在其 Agent 运行前把保留的字节导入
  接收者自己的 uploads 目录，并在持久化运行准入下校验本地与远程哈希（冲突以
  `stop_reason=artifact_conflict` 结束）。**团队文件** 面板列出 pending、saved 与 failed 版本，
  支持下载与“附加到下一个任务”的选择；`list_team_artifact`/`read_team_artifact` 可以从任意成员
  对话分页读取版本。背后的宿主契约随 extension API 0.2.11 发布：`AgentRuns.import_artifact`
  （以内容寻址方式向空闲线程导入 2 MiB）、`validate_artifact_source`、`read_artifact` 上可选的
  `expected_checkpoint_id`，以及声明各自 `artifact_root` 的沙箱适配器。限制：每个任务 4 次
  声明/附加，每个团队保留 20 个版本，单文件 2 MiB，每个 owner 的文件内容总量 64 MiB。
  ([#7817])

- **模型：** **设置 → 模型** 新增 **获取并添加模型** 与可搜索的对话模型选择器。管理员无需修改
  配置或暴露密钥即可读取一个连接的 provider 目录，搜索返回的 ID，勾选可见结果并测试/添加——
  每个选择在启用前仍需通过既有的流式工具调用探测，失败会逐个报告，停止/重试会保留已成功的
  导入，并按 provider、端点、凭证与模型 ID 去重。发现功能使用 provider 的模型列表端点（包括
  Anthropic 分页），不跟随重定向，读取上限为 20 秒、2 MiB、20 页共 2,000 个模型 ID，并标记
  被截断的目录。对话模型选择器可搜索显示名称、配置名称、ID 与 provider 标签，支持按 provider
  过滤，以及收藏/最近使用分组——其中 8 条最近使用记录保存在浏览器本地并按用户隔离。
  ([#7871])

- **前端：** 在 `/workspace/usage` 新增基于现有 console API 的 token 用量仪表盘。它通过
  `GET /api/console/usage`（发送 `tz_offset_minutes`）展示 7/30 天总量、按天分桶与按模型计数，
  并通过 `GET /api/console/runs` 展示分页的运行历史；每个运行链接到其对话，自定义 assistant
  运行会路由到该 agent 的聊天。侧边栏入口要求 `runs:read`；仅内存存储时返回 503 并说明需要
  SQLite/PostgreSQL，失败的请求不会渲染成零值。
  ([#7636])

- **知识：** 可选的知识中心扩展（`deerflow-extension-knowledge-center`）为已授权的空间新增一个
  可独立启用的工作区页面：文本、URL 与文件（最大 16 MiB）摄取，以及文档处理快照；扩展构建于
  既有知识平台与管理 API 之上，不引入新的权限、解析器或鉴权绕过。扩展贡献的页面可获得
  `/api/extensions/` 路由的 `context.requestBackend`；当过期的 `x-deerflow-plugin-viewer` 请求头
  显示登录账号已变化时，Gateway 会返回 409。无需该页面检索也能工作；`enabled` 默认为 false。
  ([#7518])

- **对话：** 网页端在任务运行时，可在输入框选择 Queue（排队执行）或 Steer（调整当前任务）。
  Queue 等当前任务结束后再执行下一条消息；Steer 让主 Agent 先处理新要求，原生子 Agent 可暂停后恢复。
  Gateway 重启后，尚未确认生效的消息可以手动重试。([#7729])


- **模型：** 管理员可在 **设置 → 模型** 中选择 StepFun（阶跃星辰），
  填写 API Key 和模型 ID 即可接入普通 API。([#7988])


- **扩展：** 已配置的智能体中间件接受 `apply_to`（`both`、`lead` 或 `subagent`，默认 `both`），
  因此 `extensions.middlewares` 条目可以只加载到主 Agent 链中，或只加载到原生子智能体链中；
  被作用域排除的条目不会被导入或构造。([#7661])

- **子智能体：** 原生子智能体可以进行思考。逐智能体的覆盖项与自定义子智能体定义接受
  `thinking_enabled` 与 `reasoning_effort`；此前原生 worker 总是以禁用思考的方式运行。请求会按
  所选模型的推理契约解析，不支持的组合会以模型专属的消息导致智能体创建失败，省略的字段沿用
  模型默认值。([#7668])

### 变更

- **工作区：** 聊天 composer 中的追问建议 chips 被替换为单个可编辑的下一条消息建议。
  在普通聊天或自定义智能体聊天中成功回复之后，空的 composer 可以把它显示为灰色占位文本；
  没有明确下一步时保持通常的占位符。Tab 或 Accept 会把建议复制进可编辑草稿，只有正常的发送动作会提交，
  Esc 或开始输入会让它在当轮消失。chips 与追加/替换对话框已被移除；提示词改为预测用户的下一条消息，
  路由返回至多包含一个字符串的数组，并过滤斜杠命令与结构化引用。`suggestions.enabled` 是唯一的设置：
  既有的 `max_suggestions` 配置与请求计数（`n`）被忽略，config 端点只返回 `enabled`。
  已停止或失败的回复不触发任何东西，编辑、附加文件或切换聊天会丢弃挂起的结果。([#9256])

- **Checkpoint：** DeltaChannel 部署现在要求 `langgraph-checkpoint` 4.3.0、
  SQLite saver 3.1.2 和 Postgres saver 3.1.3，排除会在重放时重排并行写入或
  丢失分页祖先历史的版本。顺序和 Postgres 分页契约在回归时现在会直接失败，
  不再跳过。
  随后 Postgres saver 的版本下限进一步升至 `langgraph-checkpoint-postgres>=3.2.1,<3.3`：在 3.1.3 上，
  一次未关闭的 checkpoint 列举会在其让出（yield）期间一直持有 saver 的锁，因此即使连接空闲，
  第二个池化读取也只能等待；而 3.2.1（上游 langgraph #9638）让池化操作使用独立的连接，
  并保持单连接访问的串行化。([#8139], [#9949])


- **智能体：** 运行时决策改为立足于结构化证据，而非文本启发式。延迟加载的 MCP 工具 schema 现在
  只会因显式的 `tool_search` 选择而被提升，不再因配置的关键词出现在用户消息中而被提升。LLM 错误
  分类改为读取提供方的状态与错误码，而不是把消息文本与 busy/quota/auth/burst 词表做匹配；
  OpenAI 传输错误保留其重试预算。由“立即运行”这类聊天短语触发的定时任务试用被替换为一条
  `requires_user_action: "run_once_now"` 回复，该回复指向任务卡片上的 Run once now 按钮。工具执行
  状态会投影到仅请求使用的 JSON 中，从而在提供方序列化后得以保留；回执与技能结论也不再是
  预先确定的。([#7986])
- **依赖：** 安装 `deerflow-harness` 不再连带安装 `kubernetes>=30.0.0`。provisioner 的
  `docker/provisioner/app.py` 和 `docker/provisioner/desktop.py` 都使用 Kubernetes 客户端，
  provisioner 镜像会直接安装它。后端根包在 `dev` 依赖组中保留该客户端，供 provisioner 测试使用。([#9437])


### 修复

- **上传：** 被拒绝或取消的上传批次不再删除同一会话中后来复用同名文件的更新上传。回滚原本会解除失败批次
  发布过的全部路径的链接，而当某个文件名先被删除、随后又被一次成功的上传复用时，这些过期路径仍会匹配到新
  文件——回滚旧批次因此删掉了后来的文件；开启转换时还会连带删除其转换出的 Markdown 伴随文件与归属记录，
  而此时后来的请求早已报告成功。回滚现在只移除身份仍与失败批次发布时记录一致的文件；
  仍属于失败批次的文件照常清理，原有 `413` 或取消结果不变。([#10134])

- **摘要：** 压缩输入现在保留工具执行状态，而不只是工具文本。`_summary_source_text` 此前用
  `get_buffer_string()` 渲染 `ToolMessage` 历史，而它只携带文本，因此一次失败的 `read_file` 与一次成功读
  取内容恰好包含相同诊断文本的文件，会产出完全相同的摘要器提示，摘要无法区分失败与成功。
  现在每个 `ToolMessage` 都会在文档提取、`get_buffer_string()` 与 `redact_text()` 之前，
  经由既有的 `tool_result_for_model()` 投影到请求本地副本上，因此模型视图的 JSON 信封在未修改的工具内容
  旁边携带 `deerflow_tool_meta.status`；审批通知与内容变换得到保留，存储的检查点消息绝不被改动，
  未盖章的工具消息按原样渲染，PII 过滤遵循当前策略，因此被脱敏的审批编辑保持隐藏。([#10114])

- **模型：** 位于 OpenAI 兼容端点之后的 Gemini 思考模型现在能在非流式响应与流式回放之间保留工具调用思考
  签名，因此多轮工具调用线程不再以 HTTP 400 `INVALID_ARGUMENT` 失败。在 `langchain-openai` 锁定于 1.2.1
  的情况下，`PatchedChatOpenAI` 会把工具调用解析进结构化的 `AIMessage.tool_calls` 与 `tool_call_chunks`
  而不填充 `additional_kwargs`，且它只查找顶层的 `thought_signature`，
  而不是 Google 嵌套的 `extra_content.google.thought_signature`，因此两条路径都丢失了签名。
  适配器现在在 `_create_chat_result` 与 `_convert_chunk_to_generation_chunk` 中把签名元数据捕获到
  `__deerflow_openai_tool_signatures__` 之下，以调用槽位、id 与函数名为键，因此块拼接与检查点序列化能保
  留签名，同时不会拼接流式重复，也不会仅凭元数据增量凭空造出工具调用；`_get_request_payload` 则按每次出
  现恢复嵌套与顶层两种拼写，而不打乱重复的 `tool_call_id`、`ChatMessage` 序数或 `use_responses_api` 载荷。
  这个仅用于回放的元数据键会从交给记忆提取及其 PII 脱敏的消息副本中剥离。([#9701])

- **agents：** 压缩不再抢救被后续更新完全取代的 durable-context 更新。每一批文件写入工具都会追加一条重复
  所有可见句柄的注册表更新，而摘要器此前会抢救最后一次完整刷新之后的每一条更新，因此一个线程在对话被摘要
  之后的很长时间里仍可能保留多个过时的注册表。抢救现在会在截断点的摘要一侧反向扫描候选，
  只有当该分区内更晚的正文重述了其全部字段时才丢弃一条更新，字段对照渲染器所拥有的标题定义来核验；
  部分被覆盖的更新、skill 行，以及任何可能被单独抢救的消息——当前问题、其引用、系统指令、
  动态提醒——所依赖的内容都保留，不可读的记录会保守地终止扫描。幸存的消息保持其内容、id 与顺序，
  下一次请求从幸存的注册表重新计算 Artifact 增量。([#9389])

- **沙箱：** 沙箱获取的回滚不再与默认执行器死锁。同步的写前读检查可能在等待一次进行中的沙箱获取所持有的
  scope 锁时占满最后一个默认 worker；此时若调用方取消，或 provider 返回了一个没有存活客户端的 id，
  尚未绑定资源的回滚就需要一个属于自己的默认 worker，双方都无法推进。两条回滚路径现在都改在租约管理器已
  有的清理执行器上运行，期间管理器继续持有 scope 锁，因此在空闲检查与归还之间没有其他属主能绑定该资源；
  取消仍会排空 provider 任务并向上传播。当 provider 被替换时，其旧管理器立即停止接受新的获取，
  但为已获准入的调用方保留该执行器，并在最后一次回滚结束后将其关闭，不阻塞事件循环。([#9992])

- **调度器：** 启动响应晚于租约过期恢复才到达的 cron 任务会保留恢复出的槽位，而不是回退到已经错过的那一
  分钟。对于每分钟运行一次的任务，调度器可能在 09:30:59 轮询，而 Gateway 在 09:31:01 才准入启动；
  随后租约过期时，恢复会正确地把下一次运行设为 09:32，但迟到的响应之后会把 09:31 写回任务，
  使其立即再次到期，于是同一次触发运行了两次。这个在 `next_run_at` 越过某次计划触发进入队列的时刻之后保
  住恢复槽位的游标守卫，此前只适用于固定时刻的 cron 表达式；现在它覆盖每一条 cron 表达式，
  包括 `* * * * *`。手动运行、`interval` 任务与一次性任务保持既有行为。([#9852])

- **审批：** 浏览器不再会在策略变更后把自己锁在无法发起运行的状态。composer 会存储所选的工具权限模式并随
  每次运行发送，而 Gateway 即使在 `hitl_approval` 被禁用时也会对照 `hitl_approval.allowed_modes` 校验它——
  这正是 composer 隐藏 Tool 权限菜单的状态——因此存储的 `full` 会让每次发送都以 422
  `invalid_approval_mode` 失败，且没有 UI 可以修复它。被禁用的闸门现在会忽略不合策略的模式而不是拒绝它；
  启用的闸门仍以 422 应答。composer 现在发送策略允许的模式，回退到 `default_mode`——或在最严格的允许模式
  更宽松时使用它——同时保留存储的选择以备后用。拒绝了全部暂停调用的运行会以仅拒绝（reject-only）方式重新
  启用闸门，因此其后它使用 Ask 并拒绝需要审批的调用。([#10034])

- **运行时：** 运行 journal 现在能为 `ToolNode` 与 `StateGraph` 实际产出的 `Command` 形态记录工具结果与
  Artifact 回执。`on_tool_end` 回调此前假定每个工具 `Command` 都携带映射更新，因此只做 goto 的命令会在缺
  失更新时抛出 `AttributeError`，而由有序 `(channel, value)` 通道写入元组构成的更新也以同样方式失败；
  LangChain 会记录并抑制回调错误，因此 journal 悄悄错过了工具结果事件与任何 `artifacts` 回执。
  该回调现在同时处理映射更新与有序元组写入——对每次 `messages` 写入单独用 `add_messages` 归并，
  对更早的本地写入遵循 `RemoveMessage`，为没有 id 的 `ToolMessage` 分配 id，并保留重复的 `artifacts` 写
  入——而没有消息或 Artifact 更新的命令让 journal 保持不变，消息与 Artifact 既有的列表契约也得到保留。
  ([#10070])

- **agents：** durable-context 更新不再在每新增一个 Artifact 时重述整个 Artifact 注册表。
  此前每多追加一个 Artifact，都会附加一条隐藏更新，重复此前列出的每个句柄以及注册表说明，
  因此每轮写一个文件的线程在压缩有机会缩小列表之前，要为整个列表再付一次代价。在绑定模型的请求副本上，
  纯 Artifact 更新现在被投影为自上一个可见列表以来新增或变更的行，置于 `## Artifact handle changes` 标题
  之下，而逐句柄的替换规则在 durable 权威契约中只说明一次；新快照仅在 Artifact 注入启用时固定
  `artifact_updates=by_handle_v1` 协议，因此升级线程既不改变其缓存的提示前缀，也不改变其重放链。删除、
  重排、截断的显示窗口、畸形或重复的句柄以及混合更新仍保留完整列表，存储的检查点消息不变。([#9400])

- **typesafe：** 深层嵌套的工具参数不再绕过 TypeSafe 的执行前闸门，并发评估也不再破坏其决策缓存。
  `_strict_json_failure` 以迭代方式校验输入，任意深度的字典与列表都能通过预检，但随后的 `json.dumps` 会
  抛出未被捕获的 `RecursionError`，以 provider 错误的形式逃出 `TypeSafeGuardrailProvider._prepare`（与
  `OpenAIDecisionsGuardrailProvider` 共享）：在 `fail_closed=false` 下工具未经评估便直接运行，
  在 `fail_closed=true` 下则产生 `oap.evaluator_error` 拒绝，而不是本地的 `state_unusable` 拒绝。
  现在 `RecursionError` 会与 `TypeError`、`ValueError` 一同被捕获，因此两种模式下深层嵌套的输入都会在本
  地被拒绝。其共享的 `OrderedDict` 缓存在 `_cache_get` 与 `_cache_put` 周围加上了 `threading.Lock`：
  并行执行器线程的调用此前会在 FIFO 驱逐上产生竞态，引发一个以虚假拒绝形式浮出的
  `KeyError: 'dictionary is empty'`；现在覆盖写入会把条目移到驱逐队列的尾部，因此刚刷新的决策不会第一个
  被驱逐。([#9930])

- **摘要：** 默认压缩触发阈值改为按运行模型的上下文窗口取值，而不是固定的 32,000 token，
  因此长运行不再在几乎每次模型调用之前都触发摘要。`config.example.yaml` 中的比例触发默认取运行模型所声明
  `context_window` 的 80%，并受新的 `summarization.max_trigger_tokens` 设置（默认 160000）封顶，
  这样百万 token 级的模型不会在首次摘要之前累积数十万 token。`ContextBudgetMiddleware` 会预留该运行实际
  请求的输出上限——包括 `$VAR`、带引号或被 provider 改名等各种形式的 `max_tokens`——比例从剩余的空间起算，
  因此摘要会为答案留出空间。未声明窗口的模型仍在 32,000 token 时触发，而不是永不触发。
  已有的 `config.yaml` 保留其触发设置，`make config-upgrade` 也不会给已有的比例触发添加上限。([#9995])

- **项目：** `read_project_document` 的分页在文档转换重试成功之后不再提供陈旧的字符数。
  字符数缓存此前以文档 id 与原始文件的 SHA-256 为键，而原始文本与其转换出的 Markdown 共享同一个值，
  因此一次兜底读取会把原始文本的长度播进缓存，之后的 Markdown 读取便继承了它：更长的 Markdown 可能在第一
  页报告 `truncated: false` 并藏起剩余内容，更短的则可能承诺并不存在的页。缓存键现在包含实际提供内容的文
  件路径，因此原始文本与 Markdown 各自保留独立的字符数；LRU 大小、加锁与工具的响应形状保持不变。
  ([#9583])

- **MCP：** `MCPSessionPool.close_all_sync()` 在拆除过程中不再丢失已分离的 MCP 会话属主；
  此前在 `gc.collect()` 之下，一个进行中的属主任务可能在 `__aexit__` 中途被销毁并泄漏 stdio 子进程。
  同循环路径此前只发出关闭信号便返回，没有保留进行中的属主；在异属主循环上，超时或失败的等待会吞掉错误并
  让 future 在未取消的状态下被丢弃，且各属主是在阻塞等待的内部逐一收到信号的，因此第一个缓慢的属主会拖慢
  之后每一次关闭。现在关闭信号会在任何等待之前广播给所有已分离的属主，进行中的属主通过两个循环上的
  `_track_owner_teardown` 与 `_track_detached_owner` 得到保留，超时的 future 会被取消，因此 `_shutdown`
  不会在属主循环上留下无人跟踪的残留。([#9917])

- **前端：** 从展开的受管 worker 聊天发出的 follow-up 现在能在失败后留存，而不是消失。
  composer 此前在发送时触发 `sendMessage()` 并清空文本域，因此网络或 Gateway 故障会永久丢失文本，
  而对已被接受的输入收到 `409` 之后重发，会生成全新的随机 `message_id`，可能为下一轮排队重复的指令。
  Send 与 Queue 现在使用持久化的任务输入端点，并把请求 ID 随草稿一同保存：失败时文本保持可见，
  收到确认后清空；重新加载或流结束后原样重发会复用该 ID，编辑则启用新的 ID；待处理输入列表会跨重载显示已
  排队的 follow-up，在任务停止时标记未准入的输入，并且不再混入 run 回执。([#9872])

- **Docker：** `make docker-init` 现在预拉取 `config.yaml` 中配置的 `sandbox.image`，
  而不是硬编码的 `all-in-one-sandbox:latest`，因此被固定的或来自镜像仓库的镜像才真正是沙箱将要运行的镜像。
  新增的只读查找脚本 `scripts/sandbox-image.sh` 与 `setup-sandbox.sh` 共享，负责解析所配置的值，
  对无法忠实解析的取值——环境变量引用、YAML 锚点、块标量或畸形引号——以非零码退出，而不是悄悄回退到公开默
  认值。缓存检测检查确切的镜像引用，因此 digest 固定与隐式 `:latest` 的条目无需接触注册表即可复用；
  拉取失败现在会使 init 失败而不是报告就绪，带 BOM 前缀的 `config.yaml` 也不再被归类为本地模式而跳过预拉
  取。([#9741])

- **网关：** 当 HTTP 调用方断开连接时，运行取消与先取消后流式的等待端点不再在终态化中途取消 worker。
  两个端点此前在运行管理器已请求取消之后直接 await worker 任务，因此取消等待者会对 worker 造成第二次取消，
  其 `CancelledError` 被吞掉，仿佛 worker 已正常完成。现在两条等待路径都会屏蔽（shield）worker 任务，
  同时调用方的取消仍然向外传播，终态化与清理会完整跑完，而自身以被取消结束的 worker 仍会应答 `204`。
  ([#10026])

- **运行时：** 智能体在等待一个已被取消的子任务的 run，现在会以 `error` 结束并携带可重试的消息与一个
  `error` 事件，而不是以 `interrupted` 收场。传播上来的 `asyncio.CancelledError` 此前被无条件视为有意的
  停止，因此即使没有人请求停止，流式客户端也既得不到答案也得不到失败说明。`run_agent` 现在只在中止标志已
  置位（用户中断、回滚或协同关停）、`coordination_shutdown` 已置位或宿主任务自身正在被取消时才报告中断；
  任何其他 `CancelledError` 都走通用异常路径，包括沙箱租约清理、生产者租约释放，以及一次仍会让位于与之竞
  争的真实取消的终态写入。([#9941])

- **TUI：** `deerflow --print` 在一轮以 `ask_clarification` 结束时写出澄清问题，而不是一个空行。
  print 路径此前只收集 AI 消息内容，而问题存放在该轮末尾的 `ToolMessage` 中，因此通过脚本读取 stdout 的
  调用方只得到一个换行符，尽管 `--json` 已经携带了该工具事件。`_RunOutcome` 现在会记录
  `ask_clarification` 工具事件的内容并将其作为答案返回，取代同一轮中较早的 AI 文本；
  非澄清类工具结果仍被忽略，`--json` 输出不变。([#10005])

- **运行时：** Redis 流重放不再在每一批上都重新读取保留窗口的边界载荷。订阅者的游标检查与 `XREAD` 现在运
  行在同一个只返回元数据的 Lua 事务中：完整收到的批次通过一次有界的尾部查找证明游标早于窗口，
  而更大的窗口则把游标与流的实际边界比较，以区分 id 之间的有效位置与缺口，因此当客户端重放 255 条消息加
  END 时，一条已被消费的 256 KiB 事件不再再次经网络传输。首次使用经由 `EVAL`，其后使用 `EVALSHA`；
  当出现 `NOSCRIPT`、缺少 scripting 权限或未知的脚本命令时，原有的范围事务会在同一 ACL 下重试，
  而不是让重放失败。([#10021])

- **运行时：** `RunInputControl` 现在按派发消息 id 为子智能体委托状态建立键，因此一个复用 provider 首个
  工具调用 id（例如 `call_0`）的 steer 后续轮次，不再与仍在运行的后台委托发生冲突。子智能体跟踪（`children`、
  `pending_calls`、`finished_calls`）、执行绑定、回执消息 id 与延迟用量条目此前都以裸 `call_id` 为键：
  新轮次会复用旧轮次的 `ChildInputGate` 与结果 id，`add_messages` 会原地覆盖挂起的 `ToolMessage`，
  `stop_children()` 会泄漏第一个子智能体，回执消息相互覆盖，且子智能体的 token 用量被记到错误的轮次上。
  跟踪现在以 `(dispatch_message_id, call_id)` 为键并带向后兼容的回退，`task_tool` 把派发消息 id 传入
  `child()` 与 `bind_execution()`，而 `attribute_deferred_subagent_usage` 在回退之前按
  `(id, tool_call_id)` 匹配发出调用的 `AIMessage`。([#10047])

- **调度器：** 已完结的循环定时任务在迟到的启动簿记提交时保持其已清空的 `next_run_at`。
  在 `set_next_run()` 中，`protect_terminal` 守卫此前位于固定时间的 `cron` 分支内部，
  因此一个已耗尽 `max_runs` 并在迟到的 `update_after_launch(..., protect_terminal=True)` 提交之前设置了
  `next_run_at = None` 的 `interval` 任务或非固定时间 `cron` 任务（例如 `*/5 * * * *`），
  会让过期的未来时间戳被写回，留下一个仍被排期再次触发的 `completed` 任务。该守卫现在紧跟在无操作相等性
  检查之后、任何调度类型分支之前运行，因此 `interval`、非固定时间 `cron` 与固定时间 `cron` 任务都保持
  `next_run_at = None`。([#10044])

- **持久化：** 把 LangGraph 自有的表从 `alembic revision --autogenerate` 中隐藏的迁移过滤器此前只列出了
  Postgres checkpointer 的表名，因此在真实 SQLite 数据库上 autogenerate 会提议删除 `writes`（SQLite
  checkpointer 的表）以及 `store` 与 `store_migrations`（两个后端上的 Store）——应用了这种 revision 的人
  会丢失检查点写入与 Store。`persistence/migrations/_env_filters.py` 中的 `LANGGRAPH_OWNED_TABLES` 现在
  还覆盖 `writes`、`store`、`store_migrations` 以及 Store 的 `store_vectors` 与 `vector_migrations`。
  一个测试会询问已安装的 `SqliteSaver` 与 `SqliteStore` 实际创建哪些表，因此 LangGraph 的重命名或新增会
  让测试套件失败，而不是留待未来某个自动生成的 revision 出问题；另一个测试断言没有任何 DeerFlow 表使用被
  过滤的名称——否则过滤器会把它从 autogenerate 中悄悄隐藏。运行时没有任何变化——该过滤器只作用于 alembic——
  而 `make migrate-rev` 从未受影响，因为它对照的是一次性数据库。([#10032])

- **threads：** 离开一个聊天后，其读取会继续运行：历史读取、运行读取与侧聊查找此前不携带中止信号，
  而共享的 LangGraph 客户端一次排队四个 thread 请求与四个 run 请求，因此一个排队中的读取可能在下一个聊天
  打开之后才开始，而带信号的读取也会在持有其队列槽位的同时按退避重试。聊天页面现在会在 layout effect 清
  理中、于页面关闭或另一个聊天打开时中止这些读取，并且 API 客户端不再重试已被中止的读取。
  用于完成一次运行的历史读取永远不会被中止，因为 SDK 需要它来调用 `onFinish`；被中止的流不再算作已完成的
  运行，而被中止的侧聊查找会结束第一次侧聊发送，不为被离开的聊天创建侧聊，并保留 composer 草稿。
  ([#10025])

- **数据分析：** 当有限的边界值与它们并列出现时，data-analysis 的 JSON 导出此前会静默丢弃 DATE 或
  TIMESTAMP 键为 `infinity` 或 `-infinity` 的 MAP 条目：DuckDB 的 Python 客户端把两种键都转换为同一个
  Python min/max `date`/`datetime`，而 `fetchall()` 在既有 JSON 键检查运行之前就构建了字典，
  因此 CLI 写出一份被截断的报告并以 0 退出。导出之前，`analyze.py` 会用带类型的 SQL 探针校验任意深度上
  MAP 键类型为 DATE、TIMESTAMP、TIMESTAMP_S、TIMESTAMP_MS 或 TIMESTAMPTZ 的每一列，
  抛出指名该列并建议 `map_entries(<column>)` 或键 `CAST` 的 `ValueError`，且这一切发生在读取行或打开文件
  之前。多语句 SQL 经同一守护路径校验其最后一条语句，覆盖 DuckDB 2.x 上的 `RETURNING`，
  并在 1.x 上于读取之前就使非 SELECT 导出失败；无关的 ROW 列与有限的 DATE/TIMESTAMP 键照常导出。
  ([#9826])

- **认证：** 浏览器仍持有被管理员禁用账号的会话 Cookie 时，`/login` 会返回 500 而不是登录页，
  并且在该 Cookie 被清除之前，任何人都无法在该浏览器中用其他账号登录；`/workspace`（会把被禁用账号重定向
  到 `/login`）、`/setup` 与 `/auth/callback` 以同样方式失败。原因位于认证页面的服务端布局：
  它渲染了 `AuthDisabledContext.Provider`，而该 context 位于一个 `"use client"` 模块中，
  因此在服务端它到达时只是一个不带 `Provider` 的裸引用。现在由一个小的客户端组件 `AuthDisabledProvider`
  代替渲染，`/login` 会以 200 响应，返回“This account has been disabled. Contact your administrator.”以
  及正常的登录表单，因此可以用其他账号登录。面向智能体的认证指南点名了这个陷阱，因为单元测试无法复现它。
  ([#10024])

- **知识：** 通用知识检索工具此前在失败时会丢弃 provider 的 HTTP 状态：`deerflow/knowledge/tools.py` 中
  的 `execute_knowledge_search()` 捕获 provider 异常并返回通用的脱敏错误字符串与 `artifact=None`，
  因此即使 `RAGFlowKnowledgeProvider`（`RAGFlowAPIError`）或抛出 `httpx.HTTPStatusError` 的扩展
  `RetrievalProvider` 携带了状态码，`knowledge_search`、`knowledge_entries_search` 与
  `entity_relations_search` 仍会把每一个 provider 的 4xx/5xx 归类为 `error_type="unknown"`。
  处理函数现在会从 `exc.status_code`（回退到 `exc.response.status_code`）提取经过校验的整数状态码并返回
  `deerflow_http_response` artifact，因此工具结果元数据能依据结构化证据把失败归类为 `auth`、`not_found`、
  `rate_limited`、`transient` 与 `internal`。非 4xx/5xx 的取值、非 HTTP 异常——包括消息文案提到 HTTP 状态
  码或其 `__cause__`/`__context__` 为 HTTP 错误的异常——以及 `PermissionError` 的范围拒绝仍保持
  `artifact=None`；脱敏后的错误文本、警告日志与知识源注册保持不变。([#9998])

- **运行时：** 在 `messages` 流模式下，Redis stream 桥此前为每个 token 帧等待一次 `EVAL` 往返，
  因此一旦 Redis RTT 超过 token 间隔，run 图就必须等每一个 token 写入完成后才能推进，
  一次 1500 token 的爆发要流式传输 35 秒。token 级的 `messages` 帧（包括带子图命名空间的 `messages|...`
  与 `messages-tuple`）现在按 run 排队，并由单个写入任务以非事务的管道化 `EVAL` 批次（至多 256 帧）排空，
  同时保留每帧的生产者租约检查、每个事件一个 stream ID 以及 FIFO 顺序。`values`、`updates`、`metadata`
  与 `error` 帧保持同步，并会先冲刷已排队的帧，因此写入与租约失败会在下一次 `publish()` 时浮现；
  队列仍受 `stream_bridge.queue_maxsize` 限制，`publish_end()` 与租约释放会先行冲刷，
  中止则丢弃已排队的帧，同一爆发现在 2.8 秒即可完成。文档见 `config.example.yaml` 与
  `backend/docs/STREAMING.md`。([#9967])

- **MCP：** Gateway 重启会重建 MCP 配置快照，而部署任务只保存了服务器名称，因此当该名称被重新指向另一个
  服务时，worker 会把已保存的任务 ID 发给接替者，进而可能接受接替者的结果或取消一个无关的作业。
  普通部署任务现在会在提交时把目标指纹存入 `driver_data`：HTTP 与 SSE 绑定传输方式与精确 URL，
  stdio 绑定配置的命令、参数、工作目录以及在线程工作区加入之前的环境。轮询与取消会先校验指纹，
  当目标已变化或无法校验时不联系接替者，直接把本地任务标记为 `failed`；已存储的智能体凭据引用还要求服务
  器使用智能体认证。轮换凭据或修改超时不会破坏绑定；升级前存储的任务会在下一次轮询或取消时失败。
  ([#9970])

- **skillscan：** SkillScan 的密钥令牌模式此前会漏掉紧挨着 CJK 文本书写的 API 密钥。
  `skills/skillscan/orchestrator.py` 中的 `_SECRET_TOKEN_PATTERNS` 依赖 `\b`，而在 Python 的 `str` 模式
  中 CJK 字母属于 Unicode 词字符，因此 `密钥是sk-...` 在 token 旁边没有词边界：
  CRITICAL 级的 `secret-cloud-token` 发现缺失，技能未被阻断，`contains_sensitive_package_content` 又把文
  本继续送给了评审模型。六个云 token 模式（AWS `AKIA`/`ASIA`、GitHub `ghp_`/细粒度 PAT、Slack `xoxb-`、
  OpenAI `sk-`、Google `AIza`）现在以 `re.ASCII` 编译，因此 `\b` 只把 ASCII 字母、数字与 `_` 视作词字符，
  而嵌在更长 ASCII 单词内部的 token 仍被忽略——PII 脱敏中间件此前已在它自己那份模式中修复过同样的成因。
  ([#9981])

- **agents：** 压缩现在会保留附着在当前问题上的引用与随行上下文。装配器会把引用的段落作为一条隐藏的人类
  消息紧挨着问题发送，而压缩此前只抢救问题本身，因此几次大规模读取之后，写入器只能看到问题，
  被引用的段落只存活在摘要之中。压缩现在会在切分历史之前定位问题及其附带的引用，并按 ID 以原始顺序保留它
  们，即便中间隔着日期或记忆提醒也不例外；这一反向扫描与请求裁剪共享，后者继续使用最早的索引，
  且切分点保持原位，因此早期的工具交换仍会被摘要。原始消息保留其输入封装与 PII 脱敏，
  更晚的问题会让先前的引用自然淘汰，摘要器则在其发布策略中声明这一保留规则。
  文档见 `backend/docs/summarization.md`。([#9976])

- **循环检测：** 循环检测在统计重复的 `str_replace` 尝试时现在会考虑文件版本，而改写工具描述也不再绕过上
  限。此前首次匹配的编辑无论两次之间文件是否变化都计为相同的重试，因此编辑六个待处理条目的智能体在四次后
  便止步于 `loop_capped`，而改写过描述的编辑却能让六个全部成功——若无任何匹配，十二次失败还会在没有警告的
  情况下跑完。首次匹配的替换现在会比较最近一次有效 `read_file` 结果中的目标版本，因此针对新版本的编辑计
  为进展；比较 `write_file` 与 `str_replace` 时会忽略合法的 UI 描述而保持非法描述的可区分性，
  同一首次匹配编辑的已确认失败会跨文件版本累计，直到一次成功的重试结束连击；写入之后错误类别发生变化时，
  相同请求的计数也不再被重置。文档见 `backend/docs/LOOP_DETECTION.md`。([#9971])

- **RAGFlow：** RAGFlow 工具失败时保持 provider 的 HTTP 状态可被机器读取。`RAGFlowClient._request()` 此
  前抛出 `RAGFlowAPIError` 或 `RAGFlowProtocolError` 时不携带数字状态码，且 `knowledge_search_tool` 与
  `list_knowledge_bases_tool` 都返回纯错误文本并带 `artifact=None`，因此 `normalize_tool_message()` 会把
  每一个 HTTP 失败——401、403、404、408、429、5xx——归类为 `error_type="unknown"`，下游重试逻辑无法区分认
  证失败、速率限制与瞬时故障。`RAGFlowError` 现在携带可选的 `status_code`，且仅在 HTTP 错误分支中设置（2xx
  业务码、非法 JSON、超时与连接错误仍保持 `None`），两个工具会对 400–599 响应传递
  `deerflow_http_response` 状态 artifact，而凭据与数据集 UUID 的脱敏、错误文本、直接字符串辅助函数以及成
  功的 `knowledge_sources` artifact 均保持不变，与 Jina、Browserless、Webz、InfoQuest、
  You.com 和 LightRAG 已遵循的契约一致。([#9989])

- **子智能体：** 属主循环无法排空的子代理 checkpoint 运行时不再永久留在注册表里。
  `subagent_checkpoint_runtime()` 此前只在 `runtime.closed` 为真时才移除进程级的 `_runtimes` 条目，
  因此当隔离的子代理循环已经停止、`_on_isolated_loop(runtime.stop, ...)` 抛出
  `RuntimeError("Subagent checkpoint owner loop stopped before its resources were drained")` 时，
  过期条目仍存活于 `id(parent_saver)` 之下：`has_checkpoint_runtimes()` 与
  `capture_checkpoint_runtime()` 持续解析到已失效的运行时，而针对被复用 saver id 的后续注册会以
  `already installed for this parent saver` 失败。拆除现在总会在 `finally` 块中注销该运行时并设置
  `runtime.closing = True`，因此更早捕获的派发上下文仍被既有的 `closing` 检查拦下而不会触达已失效的
  saver，`RuntimeError` 也仍会向调用方传播。([#9926])

- **协调器：** 在工具审批上暂停的受管协调 worker，其审批回复在进入图之前失败时现在能够恢复。`_drive()`
  此前只识别澄清回复，于是一条在进入图之前失败的 `command.resume` 会落到 `settle()`：有排队输入时，
  该回复被标记为 `superseded`，下一次准入会撞上 `409 approval_pending`，worker 因此卡在拒绝恢复请求的状
  态；没有排队输入时，任务失败而暂停本身完好无损。现在，当原始审批仍待处理时，
  worker 会回到 `waiting_for_input`，并且只有在校验中断与动作 ID 相互匹配、且历史自所观察的检查点向下延
  续之后，才重新打开该暂停；对更早审批的回答会让新暂停保持待处理。当只剩下检查点时，
  拒绝会以完整与增量两种模式、连同其更早的回答恢复原始任务，并保留标题与缓存的历史；
  面板与展开的聊天会渲染该决定。([#9834])

- **调度器：** 当两个 Gateway worker 扫描同一发件箱时，通知投递会遵循各自计划的重试时间。
  `claim_due_deliveries()` 此前仅凭 `status = 'pending'` 认领行，因此当一个 worker 发送失败并安排了重试
  之后，该行会在第二个 worker 完成其批次认领之前翻转回 `pending` 并带上未来的 `available_at`——第二个
  worker 便会立即发送它，而仍然宕机的接收方会在一次轮询中烧光整个重试预算，而不是等待退避期结束。
  认领的 `UPDATE ... RETURNING` 现在还要求 `available_at <= now`，因此 worker 会跳过对等方已重新调度或搁
  置的行，同时仍能认领该批次中其余到期的行，且不引入任何新的查询、锁或 schema 变更；在滚动升级期间，
  较旧的 worker 仍可提前重试。([#9932])

- **调度器：** 定时任务表单现在按 Gateway 的时区规则而非浏览器的规则解析本地时间输入，
  因此为同一本地时刻创建的一次性任务与每日任务不会再相隔一小时启动，编辑会话中创建的任务也不会再把它挪动
  一小时。表单通过新的只读 `POST /api/scheduled-tasks/preview-time`（需要 `threads:read`；
  个人访问令牌还需要 `schedules:read`）为一次性输入与截止时间预览并提交精确的 UTC 时刻，
  当浏览器的 tzdata 与服务端不一致时会同时显示两种解读结果，并在保存或复制之前要求重新进行一次预览；
  cron 预览在保留表达式的同时显示首次触发时刻。`preview-cron` 取消了 256 字符上限，
  个人任务响应携带 `local_times`，创建、
  PATCH 与 Resume 接受 `expected_next_run_at`/`expected_updated_at` 并在不匹配时回答 `409 task_changed`。
  文档见 `docs/guide/scheduled-tasks.md`。([#9899])

- **内存：** 在缺乏按智能体管理能力的后端上，按智能体作用域的记忆写入现在失败关闭，与 `memory_get` 一致。
  `memory_add`、`memory_update` 与 `memory_delete` 此前把命名智能体的请求直接转发给后端，
  因此在诸如 `HonchoMemoryManager` 这样的管理器上、以某个命名智能体发起的调用会先执行一次 `get_memory`
  读取，然后在写入时失败；这三个工具现在在任何后端调用之前，都会经由 `_agent_scope_error()` 运行同样的严
  格 `supports_agent_scoped_management is not True` 检查，并且不发起任何客户端调用即返回 JSON 错误，
  非布尔真值的 capability 标志同样失败关闭。`memory_add` 的快速路径重复预检现在也会捕获 `get_memory` 抛
  出的 `NotImplementedError`，因此实现了 `create_fact` 而未实现 `get_memory` 的后端仍然工作，
  并继续负责自己后端侧的去重。文档见 `docs/guide/memory.md`。([#9861])

- **运行时：** 手动线程压缩不再覆盖仍持有未落定中断的检查点。`runtime/context_compaction.py` 中的历史遍
  历此前停在第一个 `__resume__` 写入处并把待处理工作守卫标记为已满足，因此恢复并行暂停中的一个分支、
  恢复一个任务内先后两次 `interrupt()` 调用中的第一次、或恢复较旧检查点的唯一任务，
  都会让 `compact_thread_context` 成功，而同级或更晚的暂停仍然存活并被静默丢弃。
  `_analyze_checkpoint_interrupt_writes()` 现在只在该任务还产生了非控制输出、`__no_writes__` 或
  `__error__` 写入，或在更新的检查点上存在匹配的任务 `__resume__` 时，才把该任务的 `__interrupt__` 落定；
  遍历会跨检查点累积已恢复的任务，而不是短路返回，且 `NULL_TASK_ID` 的 resume 写入会停止祖先扫描，
  而不掩盖被检查检查点上未解决的中断。已落定的暂停、已回答的非头部中断与静态断点照旧压缩。([#9883])

- **infoquest：** InfoQuest 工具现在会解释访问被拒的原因，并指明可切换到的备选 provider。
  此前 InfoQuest API 返回的 HTTP 403 在搜索时只表现为一个通用的 HTTP 异常，而在网页抓取时会把 provider
  的响应体带进对话。`web_search` 与 `image_search` 现在返回
  `InfoQuest denied access (HTTP 403). Check account permissions and regional availability. The operator can switch web_search to DuckDuckGo in config.yaml.`，
  `web_fetch` 则指向 Jina AI Reader；状态 artifact 及其 `auth` 分类保持不变，403 响应体不会进入工具结果
  与诊断日志，且警告携带请求的 trace ID，因此运维无需开启 DEBUG 即可对照定位这次拒绝。
  DeerFlow 从不自行把查询转发给备选 provider——由运维替换 `config.yaml` 中受影响的条目。
  文档见 `docs/guide/configuration.md`。([#9936])

- **调度器：** 固定的每日 cron 在 IANA 时区规则变更后仍保持其本地日期。在 `Africa/Casablanca` 于某一个
  tzdata 版本下计划在 09:30 运行的任务，此前只存储其下一次运行的 UTC 时刻；当更新的版本把当天的本地时间
  推后一小时，存储的时刻会映射到前一个本地日期，于是调度器把同一天的报告启动了两次并耗尽 `max_runs`。
  现在推进一次运行时，会把该次触发的原始本地时间与偏移记录进新增的可空列
  `scheduled_tasks.cron_cursor_local`（迁移 `0072_scheduled_cron_cursor`），并跳过已被消费的日期；恢复、
  队列过期与启动失败推进遵循同一游标，迁移之前保存的行在偏移小于 12 小时时回退到最近日期估计，
  而编辑 cron 表达式即使在 UTC 时刻相同的情况下也会替换存储的日期。
  文档见 `docs/guide/scheduled-tasks.md`。([#9895])

- **沙箱：** 沙箱租约清理不再占用锁持有者所需要的默认执行器。`SandboxLeaseManager` 的异步释放与取消路径
  此前通过卸载到默认执行器来等待按作用域划分的锁，因此一旦每个工作线程都阻塞在那个等待上，
  必须在锁释放之前完成获取或回滚沙箱的持有者就永远无法运行，双方都陷入停滞。清理现在首先以非阻塞方式尝试
  作用域锁——即使其他作用域占满了所有序列化 worker，空闲的作用域也能释放容量——而受争用的作用域通过新的不
  使用执行器的 `hold_async_without_worker` 等待，阻塞式清理则运行在专用的 `sandbox-lease-cleanup` 执行器
  上；绑定会在锁下重新检查，且即使调用者被取消，清理也会被排空。([#9827])

- **沙箱：** 本地沙箱上的 `download_file` 现在显示与智能体写入时相同的虚拟路径。
  `LocalSandbox.write_file` 会在可执行内容中把虚拟的 `/mnt/...` 路径翻译成宿主路径，
  使脚本能跑在宿主解释器下，`read_file` 会还原这些路径，但 `download_file` 此前返回磁盘上的原始字节，
  因此下载同一脚本会泄露宿主绝对路径——`DEER_FLOW_HOME`、账号名与线程目录——并与 `read_file` 显示的内容不
  一致。`download_file` 现在与 `read_file` 共享反向解析辅助函数，只还原智能体写入的 UTF-8 文件中经过校验
  的已翻译区间，区间跟踪借助每个区间的 SHA-256 指纹在追加之后仍然有效，因此原样文档、
  既有的二进制前缀与非 UTF-8 下载保持字节级一致；`max_bytes` 上限及其 `EFBIG` 错误作用于实际返回的已还原
  字节。([#9460])

- **批处理：** PostgreSQL worker 认领持久批次条目时，不再锁定它永远用不到的每个候选批次。`claim_items`
  此前在检查调用的条目上限之前就锁定了所有符合条件批次的父行，因此当两个批次各有一条排队条目时，
  第一个 worker 会同时持有两把锁，并发的 `claim_items(limit=1)` 在第一个事务提交之前一直返回空列表，
  使 peer 在存在就绪工作时闲置。PostgreSQL worker 现在按创建顺序读取候选 ID——由迁移 0071 新增的
  `ix_subagent_batches_claim_order` 索引支撑——并在访问每个批次时重新检查其资格、
  以 `FOR UPDATE SKIP LOCKED` 取得该批次的父行锁，因此 worker 未走到的批次仍对 peer 保持可用，
  而越过已满批次继续扫描以触达就绪工作的行为也依然有效。SQLite 读取路径保持不变。([#9470])

- **主智能体：** 主智能体现在以轮次而非原始 LangGraph super-step 数作为预算。Web UI 此前在提交、
  重新生成与 HITL 恢复时发送硬编码的 `recursion_limit: 1000`，而由于每个中间件钩子都会编译为自己的图节点，
  一轮要耗费 16–18 个 super-step，因此一个普通任务会在大约 55–60 轮后以 `stop_reason=recursion_capped`
  停止。新增的 `lead_agent.max_turns`（默认 `50`；`null` 表示禁用）会根据运行实际装配的中间件链换算成
  `recursion_limit`，并在模型边界处强制执行，由同一次运行内的 Goal 续跑共享，并为每次新运行重置；
  显式的每请求 `recursion_limit` 仍作为原始 super-step 覆盖优先生效，顶层 `recursion_limit` 则仍是兜底。
  Web UI 不再发送该选项，而自定义过上限的部署经 config 版本 72 迁移后仍保留原始 super-step 预算，
  该迁移固定 `max_turns: null`。文档见 `backend/docs/CONFIGURATION.md` 与 `backend/docs/API.md`；
  Helm values 携带默认值。([#9490])

- **agents：** 动态上下文注入再次只附加到真正的用户消息上。`DynamicContextMiddleware` 此前选取最后一条合
  格的用户消息作为首次注入提醒、日期/记忆 ID 交换与午夜刷新的目标，而追加在提示之后的隐藏框架
  HumanMessage——`conversation_references` 信封、`subagent-result` 与 `extension-input` 消息——会被当作目
  标或记忆查询来源，于是隐藏的引用信封成了这一轮，真正的用户提问却被忽略。`_is_user_injection_target` 现
  在要求共享的 `is_genuine_user_message` 判定，隐藏的 HumanInputCard 回复仍是有效目标；
  首轮与午夜两条路径都会跳过服务器钉住的 `CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY` 集合中的消息，
  因此只有隐藏消息的唤醒会跳过注入，而不是重放一条已被回答过的用户轮次。完整模式的检查点回放在所选检查点
  快照与头部不同时，会从该快照推导运行前边界，因此重新生成运行的回放提示保持其原始客户端 ID 且依然合格。
  ([#9663])

- **agents：** Responses 与 Ollama 的无可视文本终止现在会被分类，而不再作为空响应重试。
  在推理块内耗尽 `max_output_tokens`（`status="incomplete"`）或因 `content_filter` 停止的 OpenAI
  Responses 调用，以及在仍在思考时命中 `done_reason="length"` 的原生 Ollama 调用，此前都不产生结束原因，
  因此回复被当作空的 `stop` 处理：`LLMErrorHandlingMiddleware` 会重试被截断的调用、
  回退到 `fallback_models`，或用通用的 `deerflow_error_fallback` 替换回复，而长度与安全守卫从未运行。
  `finish_reason()` 现在也读取 Ollama 的 `done_reason` 与 Responses 的 `incomplete_details.reason`；
  `ModelLengthFinishReasonMiddleware` 增加了 `OllamaLengthDetector(only_empty=True)` 运行时检测器，
  因此仅有思考内容的长度截断会得到 `stop_reason="model_length_capped"` 与输出上限提示；
  `TerminalResponseMiddleware`——现在也位于子智能体链上——在没有已注册检测器处理空的非 stop 回复时，
  发出一条指明终止原因的可视兜底回复，不重试也不回退。正常的空补全仍重试一次。([#9441])

- **模型：** 发送到 Responses API 的 function 工具现在默认 `strict: false`，除非工具显式选择加入。
  Chat Completions 把缺失的 `strict` 读作非严格，而 Responses 端点把它读作“schema 允许即严格”，
  在严格模式下模型可以持续书写工具调用参数而永不终止——空白流会超过流超时仍在持续，却不触发超时。
  `GuardedChatOpenAI` 会在调用方未设置 `strict` 的 Responses 载荷（`use_responses_api`/`output_version: responses/v1`）
  中，给 function 工具打上 `strict: false`，显式的 `strict: true` 保持原样，Chat Completions 载荷则不作
  改动。文档见 `backend/docs/CONFIGURATION.md`。([#9865])

- **agents：** 工具输出预算步骤现在只把文本块计入预算，因此携带说明文字的非文本块不再被悄悄从工具结果中
  丢弃。`_split_budgetable_content()` 此前把任何带字符串 `text` 字段的内容块都当作可预算文本，
  把带说明文字的 `image_url`、`reasoning`、`output_text`、未知或 provider 私有块折叠进替换文本；
  当消息的剩余内容因此为空时会跳过透传守卫，`_patch_tool_message` 仅凭替换文本重建内容，
  丢弃了该块——混入 JSON 时 JSON 照常外置，但带说明文字的块消失了。现在只有 `type` 缺失（旧式无类型文本字
  典）、为 `text` 或为 `input_text` 且载荷为字符串的块才计入预算，媒体、推理与未知块保留在替换文本旁边的
  留存内容中；同一分类也修正了 `_message_text()` 与 `_tool_message_over_budget()`/`_needs_budget()` 预扫
  描，它们此前同样把说明文字计为输出。标准 MCP 图片块与内建图片生产者从不设置 `text`，
  因此暴露面是自定义工具、扩展与非标准 provider。([#9659])

- **运行时：** full 模式的回滚现在会保留已完成工具的状态，而不只是它的回执。当下一个检查点永远不会被保存
  时，工具可以完成并留下待处理写入；而在 `full` 模式下取消后续轮次并回滚时，只有 `messages` 被恢复：
  重新附加的待处理写入保留了工具的回执，但其其他字段——reducer 历史、图像状态、自定义标记——悄悄回退到父检
  查点，于是下一轮跑在过期的历史上。full 回滚现在复用 delta 路径的 `_pending_tool_updates`，
  通过 `Overwrite` 恢复已完成工具的已物化伴随字段，并把运行前的消息列表放在最后赋值，
  使部分批次无法替换整个对话；其他通道仍从父检查点继承，delta 恢复与待处理写入的重新附加保持不变。
  ([#9847])

- **网关：** 重新生成与编辑并重跑拒绝把回退跨越隐藏的后台更新。当一次协调唤醒在单独的 run 上追加了一条隐
  藏提示和一条助手回答之后，准备路由会把原始问题选为重放基点，同时把目标 run 解析为唤醒 run，
  于是提交会回退掉消息端点仍在显示的消息，并复制用户的提示。当重放会移除一个独立的后台 run 时，
  两条路由现在都以 HTTP 409 回应，同时跨 journal 各页检查最新已确认的输入，并保留原始可见问题作为编辑基
  点；分支与历史种子保留被继承的消息，包括最后一条回答之后的隐藏提示，谱系遍历在定位更早的种子时持有最近
  的重放基点，提交会在幂等键下重新检查目标，不匹配时回答 `Replay target changed`。([#9858])

- **渠道：** IM 回复不再附带工具已拒绝的 `present_files` 批次中的文件。渠道此前直接从每次调用的参数中读
  取所请求的路径，因此当一个包含用户原始上传的混合批次被拒绝时，回复仍会附带被拒绝的文件——顶层 `status`
  保持 `success`，拒绝只体现在内容里。提取现在会把每个结果与同一 assistant 消息内它的 `present_files` 调
  用配对，因此复用调用 ID 的 provider 无法使更早的成功失效；经 `status: error`、
  错误的 `deerflow_tool_meta` 状态或 `Error:` 文本拒绝的批次，无论自动文件列表还是外发附件都会跳过，
  而流式工具帧只有在其 ID 恰好只对应一个调用时才能补上缺失的结果，含义不明的调用会被一并跳过。
  之后成功的重试仍会交付文件。([#9633])

- **infoquest：** InfoQuest 的 `web_search`、`web_fetch` 与 `image_search` 在失败时让 provider 的 HTTP
  状态保持机器可读。客户端此前只返回错误字符串，因此 `normalize_tool_message` 把每一个 4xx/5xx 的
  provider 响应——401、403、404、408、429、500、502、503、504——都分类为 `unknown`，下游的进度与错误处理策
  略无法区分认证失败、速率限制与瞬时中断。新增的 `str` 子类 `InfoQuestHTTPFailure` 携带状态码，
  同时保持客户端的字符串返回契约；工具现在返回 `content_and_artifact`，
  把 4xx/5xx 状态放进 `deerflow_http_response` 工具制品；意外载荷、传输失败与非 4xx 状态仍是不带状态的纯
  字符串，直接调用方不受影响。文档见 `docs/guide/context.md`。([#9722])

- **子智能体：** 主智能体的响应因派发上限而丢失全部工具调用时，现在会给出回答，而不是以上限提示收尾。
  当 `subagents.max_total_per_run` 被用尽时，`SubagentLimitMiddleware` 会移除剩余的 `task` 调用并附加其
  提示；一条只包含 `task` 调用的响应便再无可运行的内容，运行就此结束，用户在六个结果已全部收集的情况下收
  到的却是 `[SUBAGENT LIMIT REACHED]` 而非回答。一次运行中的首次此类截断会在 `runtime.context` 中记录一
  个收尾状态，新的 `SubagentLimitWrapUpMiddleware` 会在终端清理钩子运行之前跳回模型一次——附带一条仅写入
  请求的提示，要求它基于已有的结果作答并说明未覆盖的部分；仍然只请求 `task` 的模型照旧结束运行。
  ([#9726])

- **审批：** 拒绝一个工具可能已经运行过的审批，现在不再声称 `The tool was not executed.`。
  检查点可能在授权之后、工具结果保存之前重放一次审批，因此恢复期间的拒绝无法判断副作用是否已经发生。
  拒绝答复现在会说明工具未在本次尝试中运行；当该请求此前已被授权时，还会补充说明更早的结果未知——请检查副
  作用。`record_decision` 会在审计响应中保留 `prior_authorization` 标记，使之跨越多次重复拒绝存在，
  而不保留可用的 grant；处理失败也不再声称审批服务宕机。被拒绝的 `task` 会以审批拒绝（`subagent_approval_denied`）
  的形式落定在委派账本中，结果排在冗长的用户反馈之前，因此拒绝不再建议更改计划后重试；普通取消保留该提示。
  ([#9822])

- **数据分析：** 部分失败的 Excel 导入不再作为完整生成被缓存。data-analysis 读取器此前会跳过不可读的工作
  簿或失败的工作表，但仍发布缓存，于是后续的 `query` 仅凭可读的表回答
  `Cache hit! Using complete cached generation`，而一次临时的读取失败会跨运行持续存在。`load_files` 现在
  报告完整性：部分导入保持私有且不缓存，让下一条命令重试它；`inspect` 在列出表之前停止，
  因为恢复的工作表可能取一个曾临时指向 CSV 的 SQL 名称；部分导入下的失败查询或缺失汇总表会引导智能体重新
  运行 `inspect`，而不是列出可能切换来源的表名。Excel 缓存键带版本（`.xls` 与 `.xlsx` 为
  `complete-excel-v1`），因此较旧的部分生成会重建一次。文档见 `docs/guide/skills-and-tools.md`。
  ([#9825])

- **模型：** OpenAI 类型的模型现在为每个事件循环保留一个异步连接池。lead 智能体与其子智能体运行在不同的
  循环上，而锁定的 langchain-openai 1.2.1 会在所有设置相同的模型之间共享一个异步 HTTP 客户端，
  于是一次拿到了在另一个循环上打开的连接的调用会以 `Connection error.`（`RuntimeError: ... bound to a different event loop`）
  失败或挂起。新增的 `models/openai_connections.py` 为每个循环只构建一次池，设置相同的模型在循环内仍共享
  连接，而已关闭循环的池会被丢弃，且不会关闭其他地方活跃请求正在使用的连接。除非调用者传入了自己的 HTTP
  客户端、SDK 客户端或代理，`GuardedChatOpenAI` 都会安装该池，覆盖来自 `config.yaml` 的 `ChatOpenAI` 及
  构建于其上的适配器（Gemini 网关、MindIE、MiniMax、vLLM），代理设置、socket 选项与超时保持 LangChain 所
  选择的值。([#9866])

- **TUI：** 管道输入读取失败不再以 traceback 逃出无头 CLI。在严格的 UTF-8 解码器下，
  管道消息中的一个无效字节会在现有错误处理器之外抛出 `UnicodeDecodeError`，让 JSON 消费者面对空的流，
  并在 stderr 上留下一份 Python traceback。两条无头路径现在都在会话打开之前于各自的处理器的内部解析提示
  词：`--print` 与 `--cli` 打印一段简短的诊断信息，`--json` 还会额外发出一条终结错误记录，
  三者都以退出状态 1 退出，而空输入或纯空白输入仍保持退出状态 2。([#9905])

- **子智能体：** 在 `timeout_seconds` 到期时仍在工作的子代理，现在会把它最后的一段时间用在撰写报告上，
  而不是只给主智能体留下一条超时错误。在限额的最后五分之一时间内（至多 3 分钟），每次模型请求都会携带一
  条仅随该请求发送的 `[TIME ALMOST UP]` 提示，告诉模型停止调用工具、基于已有内容撰写报告并说明尚未完成的
  部分；`FinalTurnMiddleware` 接收一个由执行器超时计算出的 `report_at` 截止时间，时钟只在模型调用之前读
  取，限额本身保持不变。按时交付的报告会以 `completed` 返回，并带上新的 `time_capped` 停止原因——该原因已
  加入子代理状态契约、前端停止原因列表与子代理文档——而直接返回工具给出的完整答案会清除该标记。([#9903])

- **模型：** DeepSeek 与 Moonshot/Kimi 档案在修复一次畸形工具调用之后，不再拒绝每一个后续轮次。
  `PatchedChatDeepSeek._get_request_payload` 此前会剥离任何携带 `deerflow_error_fallback` 标记的
  assistant 消息，即使它仍持有工具调用，从而使 `DanglingToolCallMiddleware` 与之配对的合成错误
  `ToolMessage` 变成孤儿，于是下一个请求以 `[user, tool, user]` 的形式到达并以 HTTP 400 失败（`Messages with role 'tool' must be a response to a preceding message with 'tool_calls'`）。
  请求准备现在逐项清理工具调用——畸形条目被丢弃而同批有效的调用保留其配对结果，仍有调用存留的消息保持原样，
  纯文本的回退消息仍与其现已配对的结果一起被移除。`assistant_payload_replay` 签名现在包含
  `invalid_tool_calls` 并镜像 provider 序列化器（剥离思考块、空内容规范化、DeepSeek 文本扁平化），
  因此 `reasoning_content` 会恢复到正确的消息上。([#9813])

- **YouCom：** You.com 的 `web_search` 工具在失败时保持 provider 的 HTTP 状态可被机器读取。
  该工具现在返回 `content_and_artifact`，并把 HTTP 错误响应的状态码记录进 `deerflow_http_response` 工具
  Artifact，因此 `normalize_tool_message` 会把 401 归类为认证失败、429 归类为速率限制、
  500 归类为内部错误、503 归类为瞬时故障，而不是把所有失败一并归为 `unknown`；只有数字状态进入 Artifact，
  HTTP 错误日志不再倾倒响应体，传输故障与 `No results found` 之类的业务错误则不带状态。
  直接调用者仍收到同样的 JSON 错误字符串。([#9814])

- **MCP：** 在 MCP OAuth provider 消耗了一个刷新令牌之后取消运行，可能会丢弃它的替换令牌：
  被取消的运行会在新令牌写回之前放弃共享的交换，于是下一个运行或副本收到 `invalid_grant`，
  用户不得不重新授权该连接。一旦某个运行认领了共享刷新，它现在会在取消传播之前完成交换与写回——工具调用本
  身绝不运行，而其他等待该刷新的运行仍可立即取消。如果第一次保存失败，属主会在同一租约下把同一写入重试一
  次，而不重新请求令牌；如果两次都失败，当前管理器会保留待处理的轮换，而不是在发现时被丢弃。共享刷新保存、
  租约续期与释放会把每条 PostgreSQL 语句和 SQLite 锁等待都限制在两秒内；120 秒的令牌请求超时以及任何更短
  的数据库设置仍然适用。([#9877])

- **调度器：** 在 Gateway 重启期间取消通知投递 worker，会把已认领批次中其后所有通知都搁浅。
  worker 一次认领至多十条通知并按顺序发送，取消一次缓慢的发送会让未触碰的通知在 `sending` 中停留至多十分
  钟，而另一台就绪的 Gateway 无法认领它们。现在收到取消时，worker 会用一次有界的更新把未触碰的认领退回
  `pending`——一秒的 asyncio 超时；由于该超时无法打断 SQLite 写入者等待，`busy_timeout` 被限制在 300 毫秒，
  并在池化连接被复用之前恢复原值。只有仍持有原始认领令牌的行才会被释放，被释放的通知保留其重试与停放预算，
  对端可在下一次轮询时认领它们；被打断的发送保留其恢复策略，释放失败仍会回退到过期认领清扫。([#9889])

- **协调器：** 轮次已准入但尚未开始的受管协调 worker，在 Gateway 关停或孤儿恢复打断它时没有任何可恢复的
  检查点：`settle()` 会把未开始的 execution 标记为 `superseded`，后继者只带着 follow-up 文本运行——静默丢
  弃原始任务目标与前置依赖结果——而任务却报告 `succeeded`。现在有一个持久标记跟踪启动前已准入的 worker 轮
  次，并在原生 run 开始时被原子地消耗；被打断的被标记轮次，其后继者会收到原始的冻结消息，
  其后按顺序接上任何排队输入；被替换的尝试被排除在输入回执之外，调用者看到的是消费了其消息的那次运行。
  已开始但被打断且没有安全检查点的轮次会显式失败，线程输入列表把其未被消费的消息标记为 `not_applied`，
  聊天因此停止轮询；用户取消、澄清回复与审批回复保持其语义。([#9873])

- **运行时：** Gateway 重启之后，只要同一线程上还有更晚的运行处于活跃状态，用原始 `Idempotency-Key` 重试
  已完成的运行就会返回 HTTP 409——回放此前只查询本地的进行中状态，因此重启后的 worker 或共享同一数据库的
  peer 看不到那条持久记录。在制品归档下载期间发起同样的重试，会报告 `interrupt`/`rollback` 下存在活跃的
  检查点写入；而切换线程后的渠道重新投递会报告忙碌，而不是键不匹配。`RunManager` 现在在拒绝或替换本地工
  作之前，先通过 memory 与 SQL 运行存储上新增的 `find_idempotent_run` 为解析出的确切属主查找持久化的键，
  并在复用已存储结果之前检查原始线程，因此已完成的运行可以回放而不触碰更晚的工作；新键仍走正常准入，
  请求发生变化时仍返回 409。([#9505])

- **内存：** 优雅关停期间，`MemoryUpdateQueue.flush_sync(timeout)` 可能丢失排队的压缩前记忆快照，
  或在工作仍在途时报告成功。单趟排空此前只要遇到重新武装的防抖计时器抢先认领了新排队的工作、
  或刷新期间又有条目到达，就立即返回 `False`，即使超时预算尚有剩余；`is_processing` 与 `pending_count`
  在两次独立的加锁中被读取，因此一个竞争的计时器线程可能让 `flush_sync` 返回 `True`，
  而 LLM 抽取仍在守护线程上运行——进程退出会杀掉它；worker 忙碌时发起的 `add_nowait`/`flush_nowait` 调用
  每次都会派生一个多余的 `Timer(0)` 线程。`flush_sync` 现在在有截止时间约束的循环中排空，
  每次迭代在 `_lock` 下做一次原子检查，并在启动关停刷新之前取消防抖计时器；
  忙碌时发起的 `add_nowait`/`flush_nowait` 调用方只为活跃 worker 的后续处理设置 `_reprocess_pending`。
  ([#9458])

- **内存：** DeerMem 的兜底分词器——只要可选的 `memory-zh` 扩展依赖（含 `jieba`）未安装就会被使用——此前只
  识别 ASCII 单词与 CJK 表意文字，因此西里尔文、韩文、阿拉伯文与带重音的拉丁文文本几乎分不出任何 token。
  在可选加入的 `fact_dedup_enabled` 写入门控下，`Пользователь любит Rust` 与
  `Пользователь ненавидит Rust` 这样的俄语事实都被归约为 `rust`，相矛盾的新事实被合并进旧事实而从未存储；
  在 `retrieval_relevance_enabled` 下，俄语或韩语查询对同语言事实得分为 0.0。现在一个词是同一文字类别中
  字母与数字的连续段——拉丁文（含带重音的形式）、CJK 表意文字或任何其他文字——并附带其组合附加符号与零宽连
  接符，因此 `Pythonを` 仍产出 `Python` 与 `を`；CJK 连续段仍切分为二元组，
  两个分词器共用新增的 `core/word_runs.py`，ASCII 与 CJK token 保持不变。([#9603])

- **制品：** 引用远程媒体或现代文档 URL 的工具结果此前会被持久制品注册表丢弃：自由文本匹配器只认识一小批
  office、压缩包与图片后缀，包含 `https://files.example/render.mp4` 的工具结果产生不了句柄，
  文件在上下文压缩后即不可用，而同一 URL 以 `.pdf` 或 `.pptx` 结尾时却能正常注册。
  `_REMOTE_FILE_EXTENSION_PATTERN` 现在覆盖常见的图片、音频、视频、文档与启用宏的 Office 后缀（`.webp`、
  `.svg`、`.tiff`、`.avif`、`.heic`、`.mp3`、`.wav`、`.flac`、`.mp4`、`.mov`、`.webm`、`.mkv`、`.odt`、
  `.ods`、`.odp`、`.rtf`、`.epub`、`.pptm`、`.docm`、`.xlsm`），仍以结尾锚定，因此查询串与片段保留在引用
  中，`video.mp4x` 或 `video.mp4/download` 不会匹配。带类型的 `file`/`image` 块若重复了自由文本扫描已发
  现的 URL，现在会原地用其类型与 MIME 元数据充实该条目，保留其句柄与位置。([#9647])

- **认证：** 首次 SSO 登录会把整个 Gateway worker 卡死。`OIDCService` 此前在异步的
  `/api/v1/auth/oauth/{provider}` 与 `/api/v1/auth/callback/{provider}` 路由内同步构造
  `httpx.AsyncClient`，而构造函数会在事件循环上通过 `ssl.create_default_context` 加载 CA 证书包，
  阻塞其他请求、流与渠道协程直到完成。客户端现在改为在 `OIDCService._get_http()` 中惰性创建，
  TLS 信任通过 `await asyncio.to_thread(httpx.create_ssl_context)` 在事件循环之外加载；
  并发的首次登录按每个服务的 `asyncio.Lock` 串行化并共享同一个 SSL 上下文与客户端，
  未构建客户端时 `close()` 是无操作，而 close 之后的迟到 `_get_http()` 会抛出异常，
  而不是创建一个无人关闭的客户端。超时、TLS 校验与错误消息不变。([#9449])

- **代理策略：** `control_plane_trust_env()` 此前把两类常见的 Kubernetes 与云 VPC 控制面端点误判为外部流
  量，`HTTP_PROXY`/`HTTPS_PROXY` 因此会拦截它们。`provisioner.deerflow.svc.cluster.local` 这类
  Kubernetes service FQDN 落入了点分主机名启发式，而 RFC 6598 共享地址段 IP（`100.64.0.0/10`，Pod 网络、
  Tailscale 与 VPC 广泛使用）未被 `ipaddress` 标记为私有、回环或链路本地，于是两者都被路由到环境代理。
  `*.cluster.local` 主机名现在绕过代理；IP 字面量——包括 IPv4 映射的 `::ffff:100.64.x.x` 写法——除非
  `address.is_global` 成立，否则也绕过代理；公网地址保持不变。该策略由 Gateway 健康检查、
  渠道与 AIO Sandbox 后端共享。([#9642])

- **沙箱：** 在 Linux 与 macOS 之外的主机上，`LocalSandbox.write_file` 此前用
  `open(path, "w", encoding="utf-8")` 原地覆盖文件，而它会在写入之前截断文件，因此 `new_str` 携带孤立代
  理项（半个 emoji）的 `str_replace` 会在目标已被清空之后才抛出 `UnicodeEncodeError`——工具报告了错误，
  文件却没了，下一次 `str_replace` 以 `String to replace not found` 失败。原地写入路径现在先把内容编码为
  UTF-8，再以二进制模式写入，因此编码错误在文件打开之前就已抛出，原始内容保持完好。
  Linux 与 macOS 仍发布原子文件修订版，追加仍使用文本模式，换行符按给定内容原样写入，`write_file` 的大小
  守卫不变。([#9426])

- **网关：** 从较早的回复分支线程不再为留在源工作区中的文件继承 artifact 路径。分支此前会跳过针对历史回
  复的尽力而为的工作区复制，却在可见检查点与用于重新生成的检查点中都记录源线程的 `artifacts` 通道，
  因此即使分支已经呈现出一份新的、可下载的报告，创建分享链接仍会以 HTTP 422 失败——快照捕获试图读取一个从
  未被复制过的较早文件。从最新回复以外的任何回复分支时，`branch_values()` 现在会从两个检查点中省略被继承
  的 `artifacts` 条目；最新回复的分支保留其既有复制行为，快照捕获仍会拒绝分支所列出的不可用或不安全文件。
  既有分支不受影响，`docs/guide/sharing.md` 记载了历史分支的快照只包含该分支中呈现过的文件。([#9860])

- **jina：** Jina Reader 客户端现在把整个 Markdown 正文只是单个词 `undefined` 的 HTTP 200 信封视为其既有
  的空响应错误，而不是一个成功的来源。抓取 PDF 时可能返回真实的元数据——`Title:`、`URL Source:`、
  `Published Time:`——而 `Markdown Content:` 中只有 `undefined`，`web_fetch` 工具此前会把它当作页面文本传
  递下去，于是研究运行引用了一个其内容从未被读过的来源。该检查只对以 `Title:` 开头的 Reader 信封运行，
  因此只是提到 `undefined` 的较长段落仍然有效。它不恢复文档也不挑选回退来源；
  调用方得到 `Error: Jina API returned empty response`，可以识别证据缺失。([#9685])

- **调度器：** 定时任务编辑器不再显示空白时区，也不再对浏览器接受但未列入
  `Intl.supportedValuesOf("timeZone")` 的已保存时区抛出 `RangeError`。选择器始终只包含一次 `UTC`，
  并保留受支持的已保存或检测到的时区的原始拼写，因此即便浏览器只列出规范名称，`US/Eastern` 仍可选择；
  只有选项中缺失的已保存名称才会被探测，若浏览器无法使用它，编辑器仍显示该名称并保持不变，而标题、指令、
  间隔与 cron 表达式仍可编辑，无结束时间的间隔或 cron 任务也可以复制。保持日程不变时会以相同精度比较，
  从而保留原始的一次性时间戳。编辑或复制一次性运行或结束时间仍要求浏览器支持该时区。
  文档见 `docs/guide/scheduled-tasks.md`。([#9791])

- **agents：** `DynamicContextMiddleware` 注入的仅请求上下文现在能到达经 `use_previous_response_id=True`
  继续的 OpenAI Responses 运行。适配器只发送最后一条携带 `resp_` id 的 assistant 消息之后的消息，
  并从 provider 存储的响应重建更早的轮次，因此位于该边界之前的 UI 区域设置、客户端上下文、
  项目回退与 worker 引用注入被悄悄省略，模型一直看到的是 provider 的过期副本——例如用户已切换到 `zh-CN`
  后仍偏好 `en-US`。当仅请求上下文位于继续边界之前、worker 引用组装改写了其之前的历史，
  或该上下文的 SHA-256 指纹与服务器拥有的 `dynamic_context_response_fingerprints` 检查点通道中有界
  `resp_` id 映射不一致或缺失时，中间件会在请求副本上清空响应链 id，使完整历史得以回放；
  上下文未变时保持继续。已存储的消息保留其 id，未启用 `use_responses_api`/`use_previous_response_id` 的
  部署不受影响。文档见 `backend/docs/ARCHITECTURE.md`。([#9677])

- **内存：** 在已满的 DeerMem 存储中修正一条事实不再驱逐无关的事实。`_apply_updates` 此前在应用批次的
  `factsToRemove` 之前就执行 `max_facts` 上限，因此在容量满时它把被修正的事实与其替换一起计数，
  驱逐了排名最低的事实，然后才落地删除——留下一条无关事实消失。现在删除落地之后，更新器会对批次的候选重新
  施加同样的容量策略（不含已删除的事实），重新填回腾出的空位，因此在容量满时的修正会替换其目标且不驱逐其
  他任何事实。哪些删除落地仍由第一次裁剪决定；其修正被拒绝但目标仍被存储的替换会继续被扣留，
  因此新事实永远不会与它所矛盾的事实并排存放；审计会记录重新填充的决定。影子模式运行同样的重新填充，
  因此 `wouldEvict` 比较的是两次完整运行。([#9671])

- **持久化：** 失败的 SQLite Alembic 命令不再让数据库停留在半途的变更状态。每条在线命令现在都在一个显式
  事务中运行其 schema 变更与版本更新，因此从 `0070_group_shared_agents` 降级到
  `0068_coordination_parent_thread` 时被 `0069_batch_recovery` 守卫拒绝的降级会整体回滚——此前 `0070` 对
  `agent_shares` 与 `user_groups` 的删除在守卫运行之前就已提交，使数据库停在 `0069` 且表已被删除，
  直到 Gateway 重启才把空表重新创建出来。升级或降级到当前修订（完整 ID 或唯一前缀）的无操作命令会在另一
  个写入者旁边的读快照中运行，`-1` 之类的相对步进在 `BEGIN IMMEDIATE` 写入者下解析，`current` 保持只读，
  `ensure_version` 只在版本表缺失时加锁，`stamp`（包括 `purge=True`）保留写入路径，
  引导期的 `sqlite_reserve_migration_writer` 预留则被移除。PostgreSQL 不受影响；
  文档见 `backend/docs/CONFIGURATION.md`。([#9824])

- **扩展：** 扩展兼容性监视器现在接受 Registry 新增的 `not_applicable` 报告状态，而不是拒绝一份原本可信
  的完整报告。在 schema v1 中，该状态在集成运行之前记录一次已被证实的 Extension API 不匹配；
  此前校验会以 `ReportError: unknown status 'not_applicable'` 失败并丢弃该报告。对于必需宿主，
  该不匹配现在被归类为已确认的回归，并在既有的 `extension-compat-regression` 标签下管理一个 issue，
  issue 正文说明集成未运行；可选宿主的不匹配仅作参考，
  列在工作流摘要新增的 `Optional host API mismatches` 区块中，不打开 issue。新鲜度、全覆盖、
  CI 链接与未知状态的校验保持不变，跟踪 issue 仍然只在出现真实通过的结果或该组合离开报告时关闭。
  ([#9848])

- **持久化：** 文件智能体存储的缓存签名现在覆盖定义内容，而不是文件时间戳。`FileAgentStore.signature()`
  此前返回 `(user_id, name, config.yaml st_mtime)`，因此保持时间戳不变的已提交配置更新——粗糙的 mtime 粒
  度、同一时钟刻内的写入、保留时间戳的恢复——会保留旧令牌，而仅编辑 `SOUL.md` 完全不会改变它；
  `build_github_agent_registry()` 以该令牌作为缓存键，因此 webhook 路由继续使用过期的绑定，
  而 `store.get()` 已经读到新的定义。签名现在对发现的每个智能体的 `config.yaml` 与 `SOUL.md` 内容做
  SHA-256 摘要，可选的 soul 以存在标记参与其中，并返回排序后的 `(user_id, name, digest)` 元组——与 SQL 存
  储已采用的有效定义契约相同。缓存失效相关的 docstring 与 `docs/GITHUB_AGENTS.md` 删除了 mtime 粒度警示。
  ([#9787])

- **循环检测：** 循环检测现在能区分 glob 过滤器选中不同文件的 `grep` 重试。按规范化参数分组的成功重试此
  前把 `*.py`、`**/*.py` 与 `./*.py` 视为同一目标，因此跨文件类型搜索某个词——针对一个 glob 连续得到四个
  空结果——可能在智能体尝试 `**/*.yaml`（唯一匹配所在）之前就停止运行。成功的 `grep` 调用现在按路径、
  模式与文件范围分组：沙箱在任意深度都解析出相同匹配集的 glob（如 `*.py` 与 `**/*.py`）仍计在一起，
  而仅限根目录的 glob 与递归 glob 分开计数，因此切换范围能让运行继续存活。换用不同扩展名可以触达嵌套的匹
  配，而在等价 glob 之间循环仍会在第三次重试后警告、第五次之前停止。
  文档见 `backend/docs/LOOP_DETECTION.md`。([#9781])

- **agents：** 启用 `tool_progress` 时，触发警告后恢复正常的工具不再把过期的提示留在模型面前。
  三次搜索无结果会触发警告；当第四次搜索在下次模型调用之前成功时，工具虽然回到 `active` 且失败计数被重置，
  但模型仍同时看到有用的结果与声称搜索一无所获的提示。有用的结果现在会撤销当前运行中该工具尚未处理的警告——
  其他工具的警告保持不变，即使文本相同；恢复之后再次出现的警告仍会到达模型。状态更新与入队在同一个锁下进
  行，recorder 回调位于锁外；模型出错或响应为空后的重试只恢复仍然有效的提示。阈值与需显式启用（opt-in）
  的默认值保持不变。([#9784])

- **沙箱：** 远程 AIO 沙箱 Pod 的冷收养现在会在第一次工具调用到达之前校验该 Pod。
  没有缓存客户端的 Gateway 此前可能发布一个正在终止或已被替换的 Pod，而一次不可读的状态可能被误当作空槽
  位并触发冲突的创建。Provisioner 响应现在证实 Pod 就绪状态与 Service 创建证明，而获取在注册之前要求这一
  证明：404 状态回退为存在性检查，只在 Pod 不存在时才创建；健康的候选者要通过 UID、创建时 Service 绑定、
  Ready 与策略校验，加上一次无重定向的 `GET /v1/sandbox` 探测，然后在客户端发布之前、
  在持有所有权的情况下做最终状态复查。已确认的失败使用既有的按 UID 条件的恢复与隔离区；不确定时推迟获取，
  而失去所有权之后，获取会推迟到在途工作排空为止。没有新增 Service 权限或配置。([#9263])

- **agents：** 因省略占位符而被拒绝的 `str_replace` 现在会被打上被阻断写入的标记，因此其超长参数不再搭上
  后续每一次模型请求。`ReadBeforeWriteMiddleware` 此前对单次编辑的 `new_str` 占位符返回不带
  `WRITE_BLOCK_KEY` 元数据的裸 `ToolMessage`，而 `_batch_version_check()` 中批量 `edits[]` 的拒绝完全绕
  过了门控检查；由于 `elide_blocked_write_payloads()` 仅凭该键识别被阻断的调用，拒绝结果始终未被省略，
  一条 32,000 字符的 `old_str` 在运行的每一轮都被重发。占位符检测现在对单次与批量编辑都在文件检查与沙箱
  获取之前运行，拒绝结果经由 `_blocked_result()` 路由，从而携带 `WRITE_BLOCK_KEY` 与 `TOOL_META_KEY`；
  后续请求会用确定性的 `[payload elided: ...]` 占位符省略超长的 `old_str`，
  而存储的历史与较短的 `new_str` 保持完整。([#9802])

- **前端：** 聊天头部的 token 总量现在会在回复仍在流式输出时计入子智能体用量。子智能体调用可能出现在
  Gateway 的滚动合计中而不新增父消息，因此即使线程的真实用量持续攀升，计数器仍停留在最后一条消息的总量上。
  在启用头部总量且正在流式输出期间，两个聊天页面会在可见且获得焦点时每五秒轮询一次既有的
  `include_active=true` 用量快照；有效的快照会替换估算值，包括快照报告为零的情况，流结束后头部回到已结算
  的用量，并由一次延迟刷新覆盖首次读取之后才落地的最终写入。当 `run_events.track_token_usage` 关闭时，
  响应携带 `active_usage_tracked: false`，此时头部继续使用“已结算加可见”的估算。上下文与每轮次的显示仍使
  用各自的数据源。文档见 `docs/guide/context.md`。([#9735])

- **MCP：** 内嵌客户端的 MCP 发现现在只重试某一轮真正选中的缺失服务器。当 A 健康而 B、C 的发现失败时，
  重试 B 此前会清空已发布的服务器目录、再次联络 C，并让只需要 A 的并发读取者等待 B 的会话。
  发现现在让 A 保留其既有会话，看到同一失败的读取者共享对 B 的一次重试，而第二次失败时两者都仍能调用 A，
  由后续轮次再重试 B。等待之后会重新检查 Installation ID，因此被禁用副本的歧义 ID 会把该服务器从重试中移
  除；当配置编辑打断发现时，客户端只返回其配置与会话绑定仍然匹配的缓存工具。冷发现、
  失效后的重建以及 Gateway 刷新策略保持其原有范围。文档见 `backend/docs/MCP_SERVER.md`。([#9804])

- **技能：** `claude-to-deerflow` 技能脚本现在能对开启强制登录的 Gateway 完成认证。
  它们此前不发送任何凭据，因此 `POST /api/threads` 以 403 `CSRF token missing` 失败、`GET /api/models`
  以 401 失败，而 `chat.sh` 会静默退出，因为线程 ID 解析在 `set -e` 下于错误信息打印之前就失败了。
  `chat.sh` 与 `status.sh` 现在会发送 `Authorization: Bearer $DEERFLOW_TOKEN`——经 stdin 以 `-H @-` 管道
  传给 `curl`，使令牌不进入进程列表——且只在接受 PAT 的路由上发送（threads、runs、history、agents）；
  models、skills 与 memory 永不接收它，未设置该变量时请求保持不变。`status.sh thread <id>` 改为向
  history 路由 POST，并以退出码 1 将 HTTP 状态输出到 stderr；`chat.sh` 会打印线程创建错误并提示设置
  `DEERFLOW_TOKEN`。`SKILL.md` 与 `docs/guide/skills-and-tools.md` 记载了该令牌及其作用域。([#9775])

- **MCP：** 当同步重置在协程启动之前取消了会话创建属主时，MCP 会话等待者不再挂起。两个调用方可以共享同一
  次会话创建；该循环上的重置会分离并取消属主任务，而由于 Python 从未进入该协程，其异常处理器无法结算共享
  的 future，于是即使替换池已经开始服务，两个调用方仍在等待。属主的 done 回调现在会通过为该次创建捕获的
  future 唤醒等待者，因为注册表可能已在同一个键下持有替换者。缓存重置会退役该绑定，
  调用方由此得到 `StaleMCPBindingError` 并能重建其工具；而保持绑定有效的关闭会话则传播取消；
  已完成的结果或初始化错误不受影响，会话拆除仍留在属主任务中。([#9670])

- **后端：** 无状态的 `POST /api/runs/wait` 现在遵循与线程作用域路由相同的重用运行与存储支撑规则。
  它此前忽略 `started.reused`，于是重用的已完成运行返回的是检查点 `messages`，
  而不是持久的 `{"status": "success", "error": None}` 信封——更晚一次运行的线程状态冒充了被重用运行的结果；
  而一条没有本地任务的 `store_only` 记录会立即用过期的内存内 `running` 快照作答，而不是等待对端持有的运
  行。无状态路由现在会为非跨进程的存储支撑句柄刷新持久状态，在跨进程桥上订阅直到终态 `END`，
  完成后从存储刷新，并为重用的运行返回 `serialize_wait_run_status`。共享的 `_refresh_store_backed_run`
  辅助函数从 `thread_runs.py` 移到 `services.py`；轮询响应与错误信息脱敏保持不变。
  文档见 `backend/docs/API.md`。([#9648])

- **子智能体：** 子智能体在 `max_turns` 预算耗尽时仍在调用工具的，现在会把最后一个回合用于撰写报告，
  而不是丢掉已完成的工作。恢复此前取最后一条 `AIMessage` 的文本——对工具调用而言通常为空——因此主智能体只
  得到 `Task failed (capped: turn budget)`，而其已完成的工具结果被丢弃。在最后一个允许的回合上，
  请求现在以一条提示收尾——停止调用工具，报告哪些已完成、哪些未完成——该提示附加在各个守卫之后；
  超出预算的请求丢弃的是提示而不是工具结果，且只有提示确实发出时运行才被标记为 `turn_capped`。
  不授予额外回合，`max_turns: 1` 不会得到提示；过去会重启的 `batch_task` 条目现在返回其部分结果并标记
  `turn_capped`。文档见子智能体指南。([#9790])

- **调度器：** 加载定时任务的历史页不再为它从不返回的行统计启动次数。列表查询此前在 SQLite 排序的同时对
  每个匹配的 occurrence 投影相关的运行编号表达式，因此为高频任务打开默认 50 行的页面会把编号计数求值数千
  次——在 2,880 个 occurrence 下中位耗时 473 ms。`list_by_task` 现在先按创建时间/ID 顺序选出该页匹配的
  occurrence ID，再在同一条语句内针对该页连接投影出的运行编号与已启动运行，使同一加载降到中位 21 ms；
  运行编号仍统计整个任务的启动次数而非可见页或状态过滤后的范围，且页面在 SQLite 与 PostgreSQL 上逐字节一
  致。([#9777])

- **子智能体：** 工具调用参数包含非有限浮点数的子智能体步骤不再破坏子智能体步骤历史。`inf`、`-inf` 或
  `nan` 之类的取值——来自 `json.loads("1e400")`、`-inf` logprob 或除零——在实时 `custom` 事件中显示正常，
  但持久化的 `subagent.step` 行保留了原始数字，而历史端点经由 Starlette 严格的 `JSONResponse` 返回存储行，
  后者抛出 `ValueError: Out of range float values are not JSON compliant`，导致历史无法加载。
  `build_subagent_step` 现在把未截断的结构化参数送入规范的 `serialize_lc_object` 序列化器，
  因此持久化参数携带与实时事件相同的 JSON 安全取值（非有限浮点数变为 `null`），并在此后重新应用 8192 字
  符的参数上限，因为 `null` 比 `NaN` 更长；已超限的预览保持逐字节一致，有限值与原始 chunk 数据不受影响，
  终端/原始事件过滤保持不变。([#9776])

- **扩展：** `CompletedRunEvidenceReader.read_events()` 不再在完整事件可被获取之前就用预览替换已完成运行
  的事件。大于剩余页预算约一半的事件此前会得到有界预览且游标越过它前进，因此即使空页上仅有一个 240 kB 的
  结果也会丢失内容，Run Postmortem 在读取带有出错工具结果的已封存运行时报告 `Tool failures: 0` 并附上
  `evidence_truncated` 警示。reader 现在会度量包含游标与 `has_more` 在内的序列化后页面，
  当完整事件会溢出一个非空页时提前结束该页，把事件完整保留给下一页；超大事件仍会得到有界预览。
  结构化结果在紧凑 JSON 序列化期间可能缩短，因此存储的 JSON 字段最多可按两倍页预算获取，
  而没有存储摘要的旧式事件在被包含时会进行一次校验。([#9766])

- **工具：** `task` 上过长的 `acceptance_criteria` 列表或列出的 `batch_task` 条目现在会被拒绝，
  而不是被悄悄截短。该字段此前声明时没有上限，超过文档记载的 20×500 限制的列表会抵达
  `normalize_acceptance_criteria`，它把每条验收标准截到 500 字符并丢弃第二十条之后的一切，对模型毫无提示，
  而同一工具的 `item_template` 路径对完全相同的输入早已拒绝。`task` 参数与 `BatchTaskItem` 现在在各自的
  schema 中声明同样的界限（`maxItems: 20`、`items.maxLength: 500`，并在描述中说明），且 `task` 在派发前
  进行防护——`batch_task` 逐条检查并点名违规项——返回可操作的错误，提示缩短列表或拆分派发。
  解析不强制这些界限，因此对先前版本所接受批次的检查点回放仍然匹配；截断仅保留给已经持久化的行。
  ([#9772])

- **任务接续：** `history_search` 再次能在归档历史中找到单个汉字。CJK 连续段按二元组索引，
  因此当一条消息被压缩进归档后，对单个字符的精确 FTS token 查找——`预`、`十`、`元`——什么也匹配不到，
  尽管活跃消息仍能以子串方式找到它。当查询的唯一关键字是一个汉字时（以 `\p{Script=Han}` 匹配，
  因此基本表意文字区块之外的 `々`、`〡` 或 `﨑` 等字符也能工作），归档查找现在会以子串方式扫描存储的
  `words` 列并返回匹配的摘录，因此既有归档无需迁移即可继续可搜索。相关性模式以索引文档长度近似单项排名、
  以行 ID 作为平局决胜，批次与角色范围限定及最新优先的排序保持不变，其余所有查询形态仍走 FTS token 匹配。
  文档见 `docs/task-continuity.md`。([#9684])

- **Vercel 部署：** `vercel-deploy` 技能的 `detect_framework()` 此前会在部署时误判项目。
  六个框架检查传入的是以 `/` 结尾的前缀，而 `has_dep()` 却在原始 `package.json` 文本中 grep 斜杠之后的收
  尾引号，于是 `@remix-run/react` 这样的真实框架包永远匹配不上，而 `"name": "next"` 这样的非依赖字符串却
  会匹配。`has_dep()` 现在通过 `python3`/`python` 的 `json.load` 读取解码后的 dependency 与
  devDependency 键，当 `PATH` 上没有 Python 时，退而使用一个能处理 `\uXXXX` 转义与 UTF-8 BOM 的 POSIX
  `LC_ALL=C awk` 扫描器；若两个解析器都读不了已存在的 manifest，部署会在上传之前带着 stderr 诊断停止，
  而没有 `package.json` 的静态 HTML 照常部署。`@shopify/hydrogen` 的检查排在 Remix 与 React Router 之前，
  因此 Hydrogen 应用保持 `framework=hydrogen`；宽泛的 `@scope/` 通配改为显式包名加上命令边界层面的
  `scripts.build` 检查，因此仅客户端的包与显式 `vite build` 的项目仍会发送 `framework=vite`。
  对同一检测的后续加固：`has_build_cmd` 现在以引号感知的方式对 `scripts.build` 分词，
  并在命令位置匹配可执行文件，因此带路径前缀的构建（如 `./node_modules/.bin/vite build`）能够匹配，
  而作为其他命令参数出现的词（`echo Skipping sanity build && vite build`）不再匹配；
  显式的 `sanity build` 与 `storybook build` 命令现在优先于 `@sanity/core`/`@sanity/cli` 与 Storybook 包
  提示；畸形的 `package.json`（尾随逗号、非对象根、`NaN`/`Infinity`、部分解析器输出）在 `python3`、
  `python` 与严格的 POSIX `awk` 递归下降解析器三条路径上都会在上传之前以 `cannot parse` 诊断使部署失败，
  而不是上传 `framework=null`；合法的 `{}` manifest 与静态 HTML 部署仍然可用。([#9656], [#9794])

- **agents：** 在计划模式中，用户明确要求 todo 列表时不再败给 `write_todos` 的最小步骤数。
  指引此前自相矛盾：CRITICAL RULES 写着“DO NOT use this tool for simple tasks (< 3 steps)”而没有任何例外，
  而“When to Use”把“User explicitly requests a todo list”列为触发条件，工具描述的 IMPORTANT 行又说只有复
  杂任务才符合条件——对于一个用户要求跟踪的两步任务，关键规则很可能占上风。系统提示规则现在改为
  “Unless the user asks for a todo list, DO NOT use this tool for simple tasks (< 3 steps); just complete them directly”，
  工具描述则加上“or when the user asks for a todo list”。仅提示文本变更：没有明确请求的短任务仍然不生成
  todo 列表。([#9443])

- **agents：** 更改任何 `HarnessGuardConfig` 设置现在都会改变组装指纹。`HarnessGuardMiddleware`——默认在
  主智能体与子智能体链路上启用，带有八个行为开关——从未实现 `release_policy_parameters()`，
  因此 `collect_release_policies()` 会把它遗漏，`describe_middleware()` 回退到属性探测并只报告
  `{"probed": true}`，于是仅 `harness_guard` 设置不同的两个组装会共享同一个指纹，这与中间件契约相悖。
  该中间件现在按 `TokenBudgetMiddleware`、`ReadBeforeWriteMiddleware` 与 `ToolOutputBudgetMiddleware` 的
  方式声明 `{"config": ...}`，因此每个开关都进入指纹，显式给出的默认配置与隐式默认散列出相同的结果。
  ([#9737])

- **调度器：** 重命名 cron 任务不再跳过其待触发的 occurrence。一个原样回传任务既有 `schedule_spec` 与
  `timezone` 的 PATCH——客户端仅改标题却重发这些字段——会从墙钟时间重新计算 `next_run_at`，
  因此落在两次轮询之间的编辑会存入明天的运行时间，而今天的运行永远无人认领。`_recompute_schedule` 现在在
  有效的 cron PATCH 重复已启用任务的类型、spec 与时区时保留已存储的下一个 occurrence；
  提交的定义仍会被计算并校验，因此修改表达式或时区仍会重新调度。对于 cron 从未被规范化的已存储行，
  会在副本上规范化后再比较，因此有效编辑仍可替换畸形的历史定义；恢复（resume）与终态重新激活保持不变。
  ([#9759])

- **MCP：** 匿名调用嵌入式 SDK 的调用方不再拾取 `default` 账户的个人 MCP 工具。工具目录此前由匿名与命名
  调用方共享的存储桶决定，因此匿名会话使用的是命名账户的个人连接；委托任务的 worker 可能传入自己的上下文，
  而缓存的图会跨连接变更存活。调用方现在在流的首次推进时被捕获，贯穿委托与清理过程保持不变，
  并在步骤之间恢复宿主——省略 caller 可继承宿主，显式传入 `None` 保持匿名——个人工具在目录变更后刷新，
  状态与取消操作在图之外使用已保存的调用方，匿名与命名任务记录在分页与取消之前即已分开，
  直接调用也会恢复 ACP 工作区选择。宿主仍隔离线程历史与存储；匿名任务列举与取消接受显式的 `anonymous` 参
  数。([#9743])

- **运行时：** 跟进消息不再丢弃在崩溃前刚刚完成的工具结果。当工具写入已到达 checkpointer 但下一个检查点
  始终未提交时，线程读取能看到这些结果，而新的输入却从已提交的检查点出发，把它们落在了后面。
  在当前线程头部发送普通跟进消息时，运行 worker 现在会把末尾工具批次已完成的结果带到新的用户消息之前：
  它将可见结果与回滚快照中的待写入消息进行匹配——包括 `ToolMessage` 对象与字典形式，
  畸形条目逐条跳过——并用匹配到的 task ID 恢复伴随的状态更新（如 `viewed_images` 与 `artifacts`），
  对由 reducer 支撑的字段使用 `Overwrite`。显式输入字段优先，未完成的工具保持未完成，审批恢复、
  显式检查点回放与编辑重试仍走各自的既有路径。([#9740])

- **模型：** 两份畸形的本地 CLI 凭据不再产生错误的模型请求。`load_codex_cli_credential` 此前用
  `data.get("account_id") or tokens.get("account_id", "")` 解析账户，于是一个 truthy 但不可用的顶层值——
  空白或非字符串——会短路并遮蔽有效的嵌套 `tokens.account_id`，且周围的空白会进入 `ChatGPT-Account-ID` 头；
  回退循环现在返回第一个去除空白后非空的字符串。Claude Code 的 `expiresAt` 校验此前接受 `bool` 与非有限
  浮点数，因为 `bool` 是 `int` 的子类，于是 `"expiresAt": false` 或 `NaN` 绕过了过期检查，
  过期凭据仍可使用；`credential_loader` 现在拒绝布尔值与非有限浮点数，并跳过该凭据文件。([#9687])

- **agents：** 以含纯字符串的列表存储的工具结果——例如 `input_image` 块旁回放的截图说明文字——不再使整个线
  程在 Chat Completions 模型上被拒绝。字符串作为整个工具结果有效，但作为列表的一项无效——Chat Completions
  在工具消息中只接受 `text` 部分——而且由于结果存放在检查点里，线程的每一个后续轮次也都会被拒绝。
  当 langchain-openai 的路由把调用送往 Chat Completions 时，`ModelContentCompatibilityMiddleware` 现在会
  把 `ToolMessage` 列表中的每个字符串项包装为 `text` 部分，保持顺序与既有块；检查点保留原始列表，
  绑定 Responses 的请求保持其不变，路由检查现在跟随 `bind_tools` 转换，包括结构化输出替换模型默认工具的
  情况。([#9704])

- **MCP：** 并发调用方现在可以在各自的事件循环上等待同一次 OAuth 令牌刷新的完成信号。
  这样默认执行器就有空闲线程处理 DNS 查询和令牌存储，刷新操作不会再被等待它的调用方阻塞。
  单个调用方取消等待不会中断其他调用方的令牌刷新。([#6465])

- **前端：** 每个内建技能现在在能力中心都有一张精修的 zh-CN 卡片。展示目录此前只覆盖 23 个公开技能中的
  10 个，其余的回退到原始技能 ID 与英文 manifest 描述，使 zh-CN 卡片混杂两种语言；`bootstrap`、
  `chart-visualization`、`claude-to-deerflow`、`code-documentation`、`consulting-analysis`、
  `find-skills`、`github-deep-research`、`music-generation`、`newsletter-generation`、`surprise-me`、
  `vercel-deploy`、`video-generation` 与 `web-design-guidelines` 现在都在 `skill-presentation.ts` 中带有
  zh-CN 标题、摘要与图标。英文卡片与自定义或集成技能不变，搜索本就匹配展示的标题与摘要。
  目录契约测试现在对照 `skills/public` 断言完整性，因此新增公开技能而不带 zh-CN 卡片元数据会使 CI 失败，
  而不是悄悄回归。([#9680])

- **DeepSeek：** DeepSeek 的 `web_search` 在失败时让 provider 的 HTTP 状态保持机器可读。
  非 2xx 响应此前只把状态放进 JSON 错误文本，因此工具结果元数据把 401、429 与 503 一律分类为 `unknown`，
  ToolProgress 对重复的速率限制只显示一条通用提示。该工具现在返回 `content_and_artifact`，
  并在 HTTP 错误上附加带数字状态的 `deerflow_http_response` 制品，馈入既有的分类器：
  401/403 映射到 `auth`，429 映射到 `rate_limited`，408/503 映射到 `transient`，500 映射到 `internal`，
  302 保持 `unknown`。普通调用仍返回相同的 JSON 字符串，HTTP 200 响应内部的生成错误即使正文提到 429 也不
  携带状态制品，模型可见内容与重试策略不变。文档见 `docs/guide/context.md`。([#9714])

- **调度器：** 在 SQLite 上，用户在到期前几秒暂停或重新安排的定时任务不再照样被认领并派发。
  `claim_due_tasks` 此前用 `FOR UPDATE SKIP LOCKED` 选取候选，而 SQLite 会忽略它：在暂停或重新安排事务持
  有写者时启动的轮询读到的是编辑前快照，该编辑提交后轮询把租约写到过期行上，派发了任务并把其状态翻回
  `running`。认领现在会在读取候选之前执行 `BEGIN IMMEDIATE`——`_serialize_owner_quota` 已经使用的模式——因
  此候选读取能观察到认领之前提交的每一次编辑；PostgreSQL 不变，因为 `FOR UPDATE SKIP LOCKED` 在那里已经
  串行化，且没有 API 或 schema 变更。([#9693])

- **博客：** 博客侧边栏的“最新文章”（Recent Posts）标题现在会跟随文章语言。通过文章的语言链接在中英文之
  间切换时，此前只会更新文章本身，而“最新文章”列表仍停留在站点语言：
  博客布局在服务端渲染 `getBlogIndexData()` 时没有传入偏好语言，且共享的 Next.js 布局在仅搜索参数变化时
  不会重新渲染。布局现在会在服务端准备好两份本地化页面映射，由一个小型客户端组件根据当前 `?lang=` 查询选
  择其中一份，并以站点 locale 作为兜底；仅有单一语言版本的文章仍沿用既有的语言兜底，规范化路由、
  侧边栏与分页导航以及站点外壳的 locale 保持不变。([#9724])

- **运行时：** 写入检查点或在回滚时删除检查点都需要有效的运行租约，防止原 worker 在其他 worker
  接管后覆盖或删除检查点。PostgreSQL 在同一事务中先锁定运行记录，再用 `clock_timestamp()`
  检查租约是否过期，然后写入检查点。启用 PostgreSQL 运行心跳时，旧版 `checkpointer` 配置
  必须与 `database` 使用相同的 URL 和 schema。([#8176])

- **GitHub 研究：** github-deep-research 技能的 `tree` 输出现在让每个条目独占一行。
  含有换行符或其他不可打印字符的仓库路径（如 `note\nREADME.md`）此前会让 `format_tree` 把名称打印成两行，
  于是列表里出现了一个并不存在的顶层文件，读取列表的智能体可能对这个幻影条目采取行动。
  含不可打印字符或反斜杠的名称现在使用 Python 带引号的 `repr()` 形式，使真实换行与字面 `\n` 序列保持区分；
  缩进与目录 `/` 标记留在引号之外，普通 Unicode 名称打印不变，文件请求仍使用原始路径。
  文档见 `docs/guide/skills-and-tools.md`。([#9661])

- **知识：** 通用知识工具不再因配置兜底而阻塞 Gateway 事件循环。当运行上下文不携带 `app_config` 快照时，
  `execute_knowledge_search` 此前会内联调用 `get_app_config()`，而该调用每次执行都会 stat 并哈希配置文件，
  因此这一兜底阻塞了共享事件循环，而其他异步工具早已通过 `asyncio.to_thread` 解析配置。
  兜底现在改为等待 `asyncio.to_thread(get_app_config)`；上下文中显式的 `AppConfig` 快照会完全跳过加载，
  provider 查找、作用域校验与检索行为保持不变。`tests/blocking_io/test_knowledge_tools_offloop.py` 中的
  严格 Blockbuster 锚点会用临时配置文件驱动全部三个通用工具（`knowledge_search`、
  `knowledge_entries_search`、`entity_relations_search`），断言一次循环外的兜底加载，
  以及显式快照下零次加载。([#9608])

- **制品：** 同一 Markdown 行内返回的两个沙箱文件不再坍缩成一个损坏的制品引用。
  形如 `[月报](/mnt/user-data/outputs/report.md)和[明细](/mnt/user-data/outputs/data.csv)` 的工具结果会
  让注册表捕获一个以 `report.md)和[明细](/mnt/user-data/outputs/data.csv)` 结尾的单一路径，
  因此经由句柄读取失败，而畸形路径在检查点重载后仍然存留。注册表现在会在裸路径扫描之前用 markdown-it 的
  `parseLinkDestination` 解析 `[label](destination)` 目标，使相邻链接与尾随散文不进入所捕获的路径，
  同时成对与转义的括号仍正常工作；尾随反斜杠不再能转义换行符并吞掉下一行的路径，
  本地与远程目的地共用 `](` 之后不得有空白的检查，而位于后续链接标签中的路径会被跳过。
  只有新捕获的 Markdown 引用会变化。([#9638])

- **协调器：** 会话内的 `cancel_background_task` 工具现在会在不可逆的取消围栏落盘之前检查调用方的权限。
  `CoordinationWorkers.cancel` 此前不做权限检查就写入围栏——REST 路由要求 `runs:cancel`，
  工具路径却不要求——因此一个未持有 `runs:cancel` 的会话可以直接取消排队中或 `waiting_for_clarification`
  的任务；而对运行中的任务，围栏先落盘、`runs.cancel` 随后以 403 回应，把任务搁浅在 `cancelling`，
  直到权限恢复。`GatewayAgentRunsHost.authorize_cancellation` 会为正确的属主校验绑定宿主的句柄，
  并在写入任何内容之前施加既有的检查——对已签发上限与现行策略取交集后的 `runs:cancel` 与 `runs:read`，
  外加会话、宿主与设置状态；REST 路由与工具都经由它。在检查与围栏之间被撤回的权限仍会把任务留在
  `cancelling`，直到权限恢复（`backend/docs/task-coordination-state.md`）。([#9610])

- **运行时：** 生产者丢失后，每条 SSE 订阅与 `/wait` 调用现在都能结束，而不只是第一个恢复的读取者。
  当生产者在提交终态运行之后、写入 `END` 之前死亡时，第一个读取者会在心跳上恢复并删除过期的生产者跟踪键，
  而其他订阅者与重连客户端继续在被保留的流上等待：已删除的标记与仍存活的传统生产者无法区分。
  `cleanup_expired_producer` 现在在同一个 Lua 脚本中向被保留的流追加缺失的 `END` 并清掉过期的跟踪，
  因此任何读取者都能观察到完成；活跃生产者守卫仍然不触碰存活与未跟踪的流，相互竞争的恢复会复用既有的 END
  检查（包括可选的传统扫描），因此至多写入一个标记，被保留的条目保持其原有过期时间，
  而已经删除的流保持缺席。该行为仍由 `stream_bridge.producer_lease_recovery_enabled` 门控。
  文档见 `backend/docs/STREAMING.md`。([#9641])

- **RAGFlow：** RAGFlow 引用不再携带读者看不见的证据。当一份很长的文档标题消耗掉 `knowledge_search` 引用
  预算的大部分时，格式化器会在第一个摘录配额不足一字符的命中处停下，而当只剩一字符的余量时，
  它可能追加一条摘录全部由 `…` 截断标记构成的引用。`format_retrieval_sources` 现在在添加条目或消耗其引用
  编号之前先检查摘录：空白分块与只含标记的文本会被跳过、改用下一个命中，因此较短的标题仍能被完整引用，
  而真正的单字符答案保留其引用。文档见 `docs/guide/knowledge-retrieval.md`。([#9613])

- **制品：** 工具结果中的远程 PowerPoint 链接现在能获得持久的制品句柄。注册表的远程文件匹配器此前覆盖
  PDF、Word、Excel、图片与压缩包 URL，却漏掉了 `.ppt` 与 `.pptx`：
  `https://files.example/lesson.pptx?token=abc` 这样的下载链接产生不了句柄，在上下文压缩后即不可用，
  而同一路径上的 PDF 链接却一直正常。`_REMOTE_FILE_EXTENSION_PATTERN` 现在以不区分大小写的方式接受 `ppt`
  与 `pptx`，且匹配仍锚定在 URL 路径上，因此 `?token=abc` 或 `#slide=2` 这类查询串与片段保持原样。
  ([#9643])

- **TUI：** 当 stdout 的读取方已经退出时，Windows 上的无头 CLI 命令能干净退出。`--print`、`--json` 与
  `threads list` 此前只捕获 `BrokenPipeError`，而 Windows 把失败的写入报告为带 `errno.EINVAL` 的
  `OSError`，因此把输出经管道传给一个已退出的进程，会在答案产出之后以 traceback 收场。
  关闭管道检查现在在 Windows 上接受 `EINVAL`：命令以状态 1 退出，解释器关停时的刷新保持安静；
  其他 `OSError` 仍会抛出，而 Linux 与 macOS 在 `EINVAL` 上仍保持抛出。([#9628])

- **沙箱：** 沙箱预热现在接受目录短 ID。`deerflow/sandbox/prewarm.py` 中的预热准入此前仍只匹配完整的
  `:AioSandboxProvider`/`:VeFaaSSandboxProvider` 类路径后缀，因此 `sandbox.use: aio` 或 `vefaas` 加上
  `sandbox.prewarm: true` 会悄悄跳过推测执行，尽管 provider 目录正是为这一判定发布了 `supports_prewarm`。
  `_supports_prewarm_provider()` 现在经由目录描述符的 `supports_prewarm` 能力解析已注册的 provider——短
  ID、规范工厂与遗留别名——因此 `aio` 与 `vefaas` 短 ID 与其完整类路径一样选择加入推测执行；
  未注册的自定义 provider 仍以类名选择加入，而 `local`、`e2b` 或未知 ID 仍会跳过。
  `backend/docs/CONFIGURATION.md` 不再把预热列为仅完整类路径的消费者。([#9607])

- **模型：** Gemini 请求现在按调用出现位置跨轮次配对工具结果。provider 可能在每次响应上都合法地把工具调
  用编号为 `call_0`，当多轮对话记录重复同一个 `tool_call_id` 时，
  `ChatGoogleGenerativeAI._parse_chat_history` 会为每条 `AIMessage` 从下标零开始扫描所有 `ToolMessage`
  且不消费已匹配的条目，因此更晚的轮次会把第一轮的陈旧工具输出当作自己的 `FunctionResponse` 回放，
  而真正的结果被丢弃——或者更晚的结果被挂到更早的已中断调用上。`GeminiChatModel._prepare_request` 现在按
  出现位置隔离：ID 唯一且因果有序的对话记录零拷贝直接通过，否则每条 `ToolMessage` 与其前面最近一轮的未闭
  合出现位置配对（当并行调用共享同一 ID 时优先匹配工具名称），配对发生在携带每次调用思考签名的浅消息拷贝
  上，而 `Gemini38FlashChatModel._restore_tool_call_ids` 会把内部 ID 映射回原始线上值，
  保持每轮的结果顺序。([#9546])

- **Unbrowse：** Unbrowse 的 `web_fetch` 在失败时让两个 HTTP 状态都可被机器读取。它此前返回纯错误字符串
  （`response_format="content"`），因此 Unbrowse API 错误（401/403/429/500/503）与目标页的
  `metadata.statusCode` 在 `normalize_tool_result()` 接触到它们之前就被丢弃，
  错误分类退回 `error_type="unknown"`，而不是 `auth`、`rate_limited`、`not_found`、`transient` 或
  `internal`。该工具现在返回 `content_and_artifact`：provider 的 `4xx/5xx` 失败——由能在 deepcopy 中存活
  的 `UnbrowseHTTPFailure` 错误字符串携带——以及有效的目标页状态码，都会记录一个携带状态的
  `deerflow_http_response` 制品；而非 HTTP 错误（JSON-RPC 错误、MCP `isError`、网络故障、缺失 API 密钥、
  被阻止的 URL）与 `3xx` 重定向保持 `artifact=None`，而不是从文字中猜测状态。面向模型的文本保持不变。
  文档见 `docs/guide/context.md`。([#9577])

- **数据分析：** 当 stdout 无法编码 Unicode 时，数据分析 CLI 不再让一次成功的运行失败。在 Windows 上，
  管道可能使用 CP1252 之类的旧式代码页，因此在 `inspect`、`query` 或 `summary` 中打印 `茶` 这样的单元格
  值——或导出文件的 Unicode 名称（如 `报告.json`）——会抛出 `UnicodeEncodeError` 并以 `1` 退出，
  而此时导出已把目标文件写出。`analyze.py` 现在会在流支持时用 `errors="backslashreplace"` 重新配置
  stdout，因此 CP1252 会把 `café 茶` 显示为 `café \u8336`，而 UTF-8 流与导出的文件保留原文；
  不支持 `reconfigure` 的流保持原样。失败的 SQL 查询现在会在 stderr 上报告错误并以 `1` 退出、
  不向 stdout 打印任何内容，使 `--output-file` 处已有的文件保持原样，而不是暗示它已被重写。
  文档见 `docs/guide/skills-and-tools.md`。([#9615])

- **沙箱：** 本地沙箱的 `grep` 现在会报告它跳过的长行，而不是默默跳过对它们的搜索。`find_grep_matches`
  此前会丢弃超过 2,000 字符的行来约束正则开销，且不做任何说明，因此模型在合成日志上把 `SYNC_RETRY` 事件
  数成两次而不是三次。现在即使更短的行有匹配，结果也会追加跳过了多少长行；普通关键词搜索会让模型用
  `literal=true` 再搜索一次，重试标识携带在工具制品中，使该确认与发起它的调用配对。`literal=true` 重试也
  会搜索长行并报告覆盖情况——零命中时给出文件与行数——而不断增长的日志、发生匹配的符号链接或被跳过的文件会
  把结果标记为不完整，而不是暗示确定无误。只有 `LocalSandbox.grep` 接收覆盖参数，因此 provider 覆盖保持
  其原始签名。文档见 `docs/guide/sandbox.md`。([#9582])

- **sofya：** Sofya 的 `web_search` 与 `web_fetch` 在失败时让 provider 的 HTTP 状态可被机器读取。
  两个工具此前捕获 `httpx.HTTPStatusError` 后只返回不带制品的错误字符串，因此 `normalize_tool_message()`
  会把每个非 2xx——401 无效密钥、429 速率限制、503 服务中断——都标记为 `error_type="unknown"`，
  使进度守卫与循环检测无法区分它们。两个工具现在使用 `response_format="content_and_artifact"`，
  在 HTTP 失败时记录携带状态码的 `deerflow_http_response` 制品，`normalize_tool_message()` 将其分类为
  `auth`（401/403）、`rate_limited`（429）、`transient`（408/502/503/504）或 `internal`（其他 5xx）。
  面向模型的错误文本保持不变，provider 响应体不进入制品，而成功搜索、畸形的 2xx 载荷与传输错误保持
  `artifact=None`。文档见 `docs/guide/context.md`。([#9591])

- **运行时：** `GET /api/threads/{thread_id}` 现在在一次 saver 操作中同时物化检查点快照与其待处理写入，
  因此保留策略清理或并发的 head 移动无法再让两次读取互相矛盾，也不会把持有已存储错误或未回答 interrupt
  的线程报告为 `idle`。`deerflow/runtime/checkpoint_state.py` 中新增的 `CheckpointStateRead` 与
  `CheckpointStateAccessor.aget_with_pending_writes()` 经由按图解析的 saver 从一次元组读取返回状态、
  待处理写入与归一化后的任务状态，在当前 LangGraph 与 1.2.9–1.2.11 快照 API 上都保持 strict-msgpack 与
  Pydantic reducer 行为。待处理的 interrupt 现在优先于已存储的状态；所选检查点上的 `__resume__` 会被尊重，
  因此已回答的问题不会在恢复失败后被复活；interrupt 恢复以所选检查点的父谱系为界；回放保持其 `409` 谱系
  完整性契约，而最新 head 被移动时会进行重试，而不是与原始元组混在一起。([#9585])

- **网关：** 当分页 `offset` 越过 SQL 整数范围时，列表端点现在回答 `422` 而不是 `500`。项目文档、
  回收站文档、定时任务运行、控制台运行、子智能体批次条目、线程搜索（`POST /threads/search`）、线程任务、
  项目线程文件、项目线程与协调 worker 制品此前声明 `offset` 时只带 `ge=0`，因此从 `2**63` 起的值会直接进
  入 SQL `OFFSET`，数据库驱动抛出 `OverflowError: Python int too large to convert to SQLite INTEGER`，
  记录堆栈跟踪并暴露出 `500`。`offset` 查询参数——以及线程搜索上的请求体字段——现在携带 `le=2**63 - 1`，
  即协调路由已经施加的界限，因此越界的 offset 成为普通的校验错误，而不超过 `2**63 - 1` 的每个值行为如前。
  从不触及 SQL 的 `rules_offset` 与 `before_seq`/`after_seq` 游标被刻意保持不变。此前被排除在该上限之外
  的 seq 游标终究会抵达 SQL：`run_events.seq` 在 PostgreSQL 上是 32 位 `INTEGER`（SQLite 上为 64 位），
  因此线程、run 与项目消息及事件端点上的 `before_seq` 与 `after_seq`——外加
  `ProjectRuleRetirement.source_message_seq`——现在带有 `le=2**31 - 1`，子代理批次的 `position` 路径参数
  则获得 `le=2**63 - 1`，超出任一边界一个单位即回答 422，而不是以驱动器的 `OverflowError` 使请求失败。
  ([#9587], [#9948])

- **智能体：** 上下文裁剪现在会把携带无效或原始 provider 工具调用的 assistant 消息与其工具结果保持配对。
  `message_units` 此前只在结构化 `tool_calls` 非空时才把随后的 `ToolMessage` 归入同一单元，因此一个未通过
  参数校验的调用（`invalid_tool_calls`）或只出现在原始 `additional_kwargs["tool_calls"]` 载荷中的调用会被
  当作普通消息；于是 `LLMErrorHandlingMiddleware` 的主动预算护栏与溢出重试裁剪可能只丢弃 assistant 消息本身，
  把它的孤儿 `ToolMessage` 留在外发请求中——而此时 `DanglingToolCallMiddleware` 已经运行过——严格的
  OpenAI 兼容、Anthropic、DeepSeek 与 vLLM provider 会以 HTTP 400 拒绝这样的请求。两个裁剪器现在都会把这类
  消息与其工具结果归为一组并一起丢弃；空的或非列表的原始载荷仍按普通消息处理。([#9569])

- **循环检测：** 参数抖动检测现在会对 CJK 及其他非 ASCII 的搜索查询分词。
  分词器此前只保留由两个及以上字符组成的 ASCII `[a-z0-9_./:-]+` 连续段，因此完全用中文书写的查询产生不出
  token 集合，反复换措辞的搜索无法被检出；而仅共享一个年份 token 的不同中文查询又可能被折叠成同一目标，
  并触发过早的停止。token 现在会保留 Unicode 词（带重音的拉丁文、西里尔文、韩文），把汉字与假名连续段切分为
  字符二元组并在单字符时回退为单字符，且当文本包含 CJK 时计入单个字母与数字，因此 `F 股价` 与 `T 股价`
  保持可区分；仅含 ASCII 的查询分词结果与之前完全一致。查询包含汉字、假名或谚文的成功 `web_search` 调用，
  还必须在包括 `time_range` 等过滤器在内的同一个有序目标上达成一致，才会计为同一次尝试；混合查询仅大小写
  不同的重试仍计为同一个循环目标，而 `最新`、`查询` 或 `tips` 之类的常见修饰词不再掩盖重试。分组仍是启发式的，
  仍可能漏检换措辞的情况；相关限制已记录于 `backend/docs/LOOP_DETECTION.md`。
  过滤器作用域现在也会区分非 CJK 重试：一条英文查询横跨 `day`、`week`、`month` 与 `year` 尝试时会逐个跑
  遍所有时间窗口，而不是折叠成一个在第四次空搜索后就停止的目标；`max_results` 则移出过滤器作用域，
  因为 provider 可以覆盖所请求的数量，因此只改变请求数量的重试仍会在返回结果不再变化时停止。
  ([#9544], [#9612])

- **工具：** `tool_search` 中以结尾锚定的正则查询现在能匹配延迟工具的名称。此前裸查询先在名称与描述拼接后的文本上匹配，
  工具名称只在该匹配之上再检查，因此 `^alpha_search$` 与 `_search$` 什么都找不到：即使描述为空，名称之后也会留一个
  分隔用的尾随空格，结尾锚点永远匹配不上待搜索文本，工具也就无法晋升进下一个模型轮次。现在名称会单独匹配，
  并排在仅出现在拼接文本中的工具之前，而横跨两个字段的模式（如 `alpha_search.*records`）仍可通过拼接检查生效。
  正则预算、结果上限以及 `select:`、`keywords:` 与 `+required` 模式均保持不变。文档见 `docs/guide/mcp.md`。([#9559])

- **网关：** 当流清理与订阅者的首次读取竞争时，跨 worker 的 SSE 订阅者不再挂起。`/runs/{run_id}/join`、
  `/runs/{run_id}/stream` 与幂等的 `POST /runs/stream` 重试都经由 `sse_consumer` 订阅，其首个条目的缺失流防护
  此前检查的是未经刷新的 `store_only` 准入快照——一条状态仍为 `running` 的记录。当属主 worker 在准入之后、
  对端首次读取之前完成并删除了 Redis 流时，消费者永远无从得知运行已结束，并持续发出 `: heartbeat` 帧。
  现在在第一个静默心跳上，`sse_consumer` 会把复查交给心跳既有的按所有者范围的孤儿恢复查找；当终态记录没有流时，
  它会以既有的终态帧结束运行——默认为 `event: end`，携带 `Last-Event-ID` 游标的重试为 `event: gap`，
  或设置了 `emit_gap_on_missing_stream` 时也用 `event: gap`——而不是空转。`/runs/wait` 路径所用的
  `_consume_until_terminal` 现在也把这一 `missing` 完成原因视为终态。([#9565])

- **智能体：** 以 Windows 保留设备名命名的自定义智能体在创建时会被以 `422` 拒绝，而不再触及存储。
  `^[A-Za-z0-9-]+$` 语法此前允许 `NUL`、`CON` 与 `COM1` 之类的名称，而自定义智能体名称会成为
  `{base_dir}/users/{user_id}/agents/{name}/` 下的一个目录，因此在 Windows 主机上 `POST /api/agents` 会在
  `mkdir` 之后以 `500 Failed to create agent` 失败，而 Linux 主机则会悄悄创建一个 Windows 无法打开的目录。
  `validate_agent_name(..., for_creation=True)` 现在把共享的 `windows_incompatible_segment()` 检查应用于
  `POST /api/agents`、`POST /api/agents/import` 与 `GET /api/agents/check`，并且两个存储都拒绝在定义的首次
  写入时铸造保留名；仅含 `memory.json` 的目录不算既有智能体，而当名称无人持有时 `PUT /api/agents/{name}`
  仍回答 `404`。较旧 POSIX 版本存储下来的保留名保持可读、可编辑且可删除，而 `reviewer` 与 `a1-b2` 之类的
  普通名称不受影响。
  运维者的文件到 SQL 迁移保留专用的 `SqlAgentStore.import_existing()` 路径，使已存储的保留名定义以幂等方
  式迁移——重跑会跳过已导入的行，源文件保持原位；文件存储的首次写入守卫现在只查询目标用户的 `config.yaml`，
  因此共享定义或仅含 `memory.json` 的目录不再授权铸造每用户的保留名，而既有的用户自有定义保持可编辑。
  ([#9572], [#9616])

- **认证：** 重复邮箱的注册在被拒绝之前不再消耗 bcrypt CPU。`LocalAuthProvider.create_user` 会
  先查询邮箱，并在 `hash_password_async` 运行之前抛出既有的 `email_already_exists` 错误，因此对
  已注册地址（包括大小写变体）反复发起的公开 `POST /api/v1/auth/register` 请求不再消耗哈希工作
  与共享的执行器线程。当并发竞争绕过预检查时，仓储层的插入仍会强制唯一性。([#8873])

- **中间件：** 扩展 `deerflow_tool_meta` 中的畸形标签不再在工具执行之后破坏智能体。启用 `tool_progress` 时，`error_type` 的取值为列
  表或 `recommended_next_action` 的取值为字典，都会在中间件格式化进度提示或阻断理由时抛出 `TypeError`，中断运行。提示与阻断格式化现在回退到通用的警告
  或阻断文案，未知的后续动作不再追加后缀；原始工具结果原样返回，合法的不可恢复停止仍会阻断下一次调用。进度跟踪默认关闭。([#9429])

- **网关：** 轮询运行的客户端现在能得知运行出错的原因。当 `status` 为 `error` 时，运行详情、列
  表与分页列表响应会返回 `error` 字符串：对 `recursion_capped`，它解释步骤上限，可用时包含有效
  的 `recursion_limit`，并建议发送一条消息以继续；任何其他失败返回通用的 “Run failed.” 摘要，使
  原始异常文本保持私密。非错误运行省略该字段，`stop_reason` 仍是程序化信号。文档见
  `backend/docs/API.md`。
  `/wait` 响应与运行 worker 现在遵循同一契约：`serialize_wait_run_status` 对每个失败的运行都返回非空
  `error`——记录的消息非空时用它，没有存下解释的 `recursion_capped` 记录用步骤上限解释（已知时带有效的
  `recursion_limit`），否则用通用的“Run failed.”摘要，`__error__.message` 与之保持一致——而消息文本为空的
  worker 异常会存为“`<Type>` failed without an error message”，因此持久化记录与流的 `error` 帧都不会携带
  空字符串。([#9519], [#9619])

- **Telegram：** 当 Telegram Bot API 在 60 秒内联等待预算内给出确认的 `RetryAfter` 时，附件上传会重试一次。
  洪泛等待 429 意味着 Telegram 在处理之前就拒绝了上传，因此单次重试不会重复照片或文档；而提示超过预算、缺少提示、
  传输错误与取消都保持单次尝试，不再占用共享的入站 worker。因尺寸被拒的照片发送仍保留其唯一一次的文档兜底。
  文档见 `docs/guide/im-channels.md`。([#9563])

- **子智能体：** 子智能体派发的持久化步骤历史按发出它的 assistant 消息界定作用域，因此翻阅某次派发的步骤不再
  返回后续派发的事件——后者的模型复用了同一个工具调用 ID。实时 `task_*` 事件在有其所属 assistant 消息 ID 时
  会携带 `dispatch_message_id`，并且它会被复制进持久化 `subagent.*` 事件的内容与元数据。运行事件端点
  （`GET /api/threads/{thread_id}/runs/{run_id}/events`）接受 `dispatch_message_id` 过滤器，它会在分页上限之前
  与 `task_id` 组合；不携带该参数的请求仍读取旧数据行，而未声明该过滤器的扩展提供的存储会以 HTTP 501 回应派发查询。
  `RUN_EVENT_STREAM.md` 与 `run_event_stream_contract.json` 记载了该字段。
  Web UI 现在以同样方式界定子任务卡片的作用域：展开的卡片用发出它的 `dispatch_message_id` 与工具调用 ID
  请求步骤历史（因此模型都复用了 `call_0` 的两次派发无法再显示彼此的步骤），审批之后卡片查询实际执行该任
  务的运行，而无法归属于某一次派发的步骤会被标记为不可用，同时结果与用量保持可见。([#9566], [#9594])

- **Artifact：** 工具结果中纯字符串列表项内的文件引用现在会被 Artifact 注册表捕获。LangChain 工具可以返回诸如
  `["Saved", "/mnt/user-data/uploads/notes.txt"]` 的列表；此前两个字符串都被跳过，而结果仍被记录为已处理，
  因此一旦原始消息离开上下文，后续工具调用就没有该文件的持久句柄。字符串项现在走与显式文本块相同的文本扫描器，
  混合结果按引用顺序去重。设置 `detect_refs_in_text=false` 可禁用文本扫描。([#9575])

- **Webz：** Webz.io 的 `web_search` 工具在失败时保持 provider 的 HTTP 状态可被机器读取。它现在会把状态码作为
  工具 Artifact（`deerflow_http_response`）返回，因此工具结果的元数据会把失败归类为认证失败（401）、
  速率限制（429）、瞬时故障（503）或内部错误（500），而不是让状态码埋在错误文本里；超时与其他传输故障仍不归类，
  而返回零行的成功搜索仍报告 `success`。文档见 `docs/guide/context.md`。([#9568])

- **控制台：** 当 provider 未上报 token 用量时，控制台成本合计不再低估子智能体批次的支出。
  未计量计费的批次尝试现在会作为缺失用量的尝试存储，像已计量的尝试一样按模型区分并带日期，
  `/api/console/stats` 与 `/api/console/usage` 对每个受影响的日、模型及窗口合计报告 `null` 成本，
  而不是只对已计量的 token 计价。已计量的 token 计数以及 `total_batch_items` 与 `batch_items` 计数保持不变，
  后续上报了用量的重试也无法补上更早尝试的成本，而只有缺失上报的模型不会在按模型细分中新增任何行。
  文档见 `docs/guide/workspace.md`。([#9552])

- **脚本：** `detect_uv_extras.py` 现在能读取单行的 flow 风格 YAML 映射，因此写作
  `database: {backend: postgres}`、`checkpointer: {type: postgres}` 或
  `channel_connections: {enabled: true, discord: {enabled: true}}` 的段落现在能解析出对应的 uv extras。
  此前的逐行解析器只匹配块风格的段落，因此一份同版本的 flow 风格 `config.yaml` 会让 `make dev` 与
  `make start` 在缺少对应 `--extra` 标志的情况下完成同步，导致 postgres、redis 或渠道依赖未被安装。
  含逗号、冒号、花括号和 `#` 的带引号值（包括普通 database URL 中的 `#`）都能正确解析，
  而多行或畸形的 flow 映射会被忽略而不是被误判。([#9556])

- **线程：** 当聊天从流重放间隙中恢复时，已提交的问题保持可见。重连时客户端会把本地保存的输入合并进持久化 checkpoint：
  复用了输入 ID 的隐藏动态上下文消息不再遮住该问题，问题会在该位置以隐藏副本的序号恢复，从而排在更晚的历史之前；
  而恢复的流上以新键到达的问题回显会在原处更新既有轮次，而不是丢弃问题或把它显示两次，即便更早的历史页仍在加载中
  也是如此。文档见 `docs/guide/workspace.md`。([#9562])

- **智能体：** 在经过压缩的卡片轮次之后，工具调用后的空终端响应不再被当作静默成功。压缩会把
  Human Input Card 的回答保留为隐藏的用户消息，而 `TerminalResponseMiddleware` 守卫在定位当前用
  户轮次时会跳过它，因此一个完成了工具运行、随后返回空最终响应的模型既不会留下后备文本，也不会
  留下用于错误统计与重试的 `deerflow_error_fallback` 标记。守卫现在用共享的
  `is_genuine_user_message` 定义定位轮次，因此隐藏的卡片回复会开启当前轮次，而来自回复之前的工
  具结果与隐藏注入的上下文仍然不会。([#9527])

- **TUI：** 当 stdout 在非 UTF-8 编码（例如 Windows ANSI 代码页）下被重定向或经管道输出时，
  无头的 `--print` 与 `--json` 不再因 `UnicodeEncodeError` 崩溃：`--print` 会把代码页无法编码的字符替换为
  `?`，`--json` 则转义非 ASCII 字符，使 JSON 记录对读取它的脚本保持无损，仅在 stdout 为 UTF-8 时才原样
  保留非 ASCII 字符。`PYTHONUTF8=1` 时仍以 UTF-8 输出。文档见 `backend/docs/TUI.md`。
  纯文本的 `deerflow threads list` 表格现在也走同一套 stdout 不可编码处理策略，因此单个标题里代码页无法
  编码的字符——例如经 GBK 管道输出的表情符号——不再以 `UnicodeEncodeError` 丢弃整份列表；
  无法编码的标题字符会打印为 `?`，UTF-8 下标题保持原样，而 `--json` 路径（在本变更之前就已提前返回）与存
  储的标题不受影响。([#9557], [#9906])

- **批处理：** 子智能体批次的 JSONL 结果导出现在按条目 `position` 键集翻页，而不是按递增的 `OFFSET` 翻页。
  每页查询现在会连同所有者与线程一起过滤 `(batch_id, position)` 索引，并在该页开始流式输出之前释放连接，
  而不是每一页都重新读取批次并跳过已导出的行：一次 5000 条目的导出发出的查询数约减半（1004 次降至 503 次），
  中位延迟大约降低三分之一；10 行的分页与 JSONL 格式保持不变，页间发生位置偏移时既不会跳过也不会重复任何行。([#9543])

- **数据分析：** data-analysis 技能的 `inspect` 与 `summary` 输出把多行的表名与列名保持在单行。
  表标签、schema 行、非空计数、样例表头与样例值、汇总表头与 top 值，现在把回车与换行显示为
  `\r` 与 `\n`——即查询结果已经应用的可见转义——而不是把一行拆散到多行输出；DuckDB 仍接收原
  始标识符。文档见 `docs/guide/skills-and-tools.md`。([#9402])

- **协调器：** 删除父对话时，如果 OpenSandbox 无法预留清理容量，Gateway 会返回 HTTP 503，
  活跃的子 worker 继续运行。OpenSandbox 可通过可选的 `prepare_thread_storage_deletion` 钩子，
  在停止 worker 前预留容量并检查远端沙箱的健康状态，待 worker 停止后再清理存储。对于不支持
  该钩子的旧版 provider，若清理存储时容量不足，Gateway 也会返回 HTTP 503，但此时 worker
  任务的状态已是 `cancelled`，对应运行的状态已是 `interrupted`。两种失败都会保留父级链接和
  待处理的唤醒请求以便重试。Gateway 仅在存储和检查点均清理成功后才清除它们。持有删除预留期间，
  新的 worker 输入、暂停回复、重开已完成的 worker、在父对话下新建任务以及运行准入请求都会收到
  HTTP 409（“Parent conversation is being deleted”）。重放已接受的输入仍会返回原始回执。([#9501])

- **Artifact：** 对于经由 `RunnableConfig` 传递线程 ID 的 SDK 调用方，Artifact 捕获现在可以
  工作。`ArtifactCaptureMiddleware` 此前只从运行时上下文——Gateway 所用的载体——读取线程 ID，
  因此由 `RunnableConfig.configurable.thread_id` 驱动的调用捕获不到任何内容：带有效输出路径的
  工具结果不会产生 `tool_artifacts` 条目，模型也永远看不到文件引用。当两种载体同时存在时运行时
  上下文仍然优先，而没有 runnable 上下文的独立 hook 调用也保持可用。([#8879])

- **记忆：** 把一条 DeerMem 事实编辑成与另一条事实相同的文本，现在会以与创建时相同的
  `Duplicate fact` 冲突被拒绝。此前只有创建会检查重复，因此两个写入者可以把不同的事实编辑成相同
  文本，让一个满载的桶持有近似重复的条目，而搜索与注入的上下文会把它们返回两次。该比较会修剪
  空白、进行大小写折叠并规范化行尾，跳过事实自身的 id，因此改写自身大小写仍然可行，且现在会在
  读-检查-写临界区内运行：在清单修订冲突之后，编辑会对照新文档复查（至多三次尝试），而目标事实
  已改变的过期编辑会被拒绝，而不是直接落库。被拒绝的编辑使已存储的事实保持不变，仅类别或置信度
  的编辑跳过文本比较，且既有的 HTTP 409 响应保持不变。文档见 `docs/guide/memory.md`。([#9255])

- **协调器：** 轮询协调任务不再返回与同一响应中的 worker 状态相矛盾的修订号。`GET
  /api/coordination/tasks/{task_id}` 与线程的 `coordination-tasks` 列表现在从同一个数据库快照读
  取任务修订号、其执行行与列表计数（SQLite 用显式读事务，PostgreSQL 用只读的可重复读事务），因
  此在两次读取之间完结的 worker 不再让 `expected_revision` 落后报告的暂停一步。使用此类轮询返回
  的修订号取消时，在没有任何变化的情况下不再以 HTTP 409 失败，而真正过期的修订号仍会冲突。文档
  见 `backend/docs/task-coordination-state.md`。([#9518])

- **前端：** 在审批移动任务之后，子任务卡片会跟随实际执行该任务的运行。来自某个运行的派发在其审
  批落定后可以在后继运行中启动，但卡片此前一直查询被暂停的运行，因此在 Steer 之后它会报告
  “Subtask failed” 或显示空时间线。每张卡片现在从自己的待定或最终工具消息识别正在执行的运行：后
  继运行期间，原始卡片显示 “Running subtask”，展开它时从该运行加载步骤并丢弃来自被暂停运行的过
  期步骤，而同一运行内重复的调用 ID 仍会抑制歧义步骤。加载更早的消息也会把每个兄弟工具结果（例
  如 `read_file` 输出）与其调用保持在一起，因此文件内容不再浮现在卡片上方。文档见
  `docs/guide/subagents.md`。([#9529])

- **渠道：** IM 回复现在保留重叠的文本增量，而不是把它们折叠。渠道管理器此前把任何以缓冲文本开
  头的更长分块当作累积快照，因此以 “1” 然后 “12 records” 流式输出的回复会渲染成 “12 records” 而
  不是 “112 records”，而 “谢” 之后跟着 “谢你” 会在流式预览中丢失重复的首字符。`AIMessageChunk`
  载荷现在总是按消息 ID 作为增量追加；其他助手载荷保留累积文本兼容性，最终的 `values` 快照仍会
  纠正回复。
  来自工具步骤的早期 `values` 快照不再赢得最后一次编辑：更新的助手文本只有在其到达晚于该快照且 Gateway
  以 `end` 结束流时才替换快照的回答，因此显示“112 records”的预览不再在最后一次编辑时回退为工具步骤的
  “Let me check.”；取消与提前的 EOF 保留快照的回答，推理块不会进入回复，而澄清问题与附件仍来自快照。
  ([#9532], [#9602])

- **网关：** 当一个拥有相同或更短标签的后台 worker 在编辑后幸存时，编辑消息不再重新附加该编辑已
  删除的技能或扩展提及。提及修剪此前把 worker 的 `@label` 区间计为技能的区间，因此把 “Use
  @bootstrap then ask @bootstrap” 编辑为移除技能时，会把技能悄悄重新注入重跑。worker 提及区间现
  在在源文本与编辑后文本上被对称排除：已验证的区间被直接排除，而没有存储区间的遗留 worker 只把
  完整标题匹配预留到源消息已确立的多余出现次数以内，且不会把猜测的位置绑定到任务 ID。编辑
  composer 也只在恰好有一个空闲放置位置、且没有共享该标签的技能或扩展选择时，才自动放置遗留
  worker 区间。([#9503])

- **前端：** worker 线程中过期的工具审批卡片会在最新线程元数据报告暂停已解决时立即清除。经由
  worker 面板（或从另一个标签页）批准受管后台 worker 会刷新线程元数据与运行，但流 hook 缓存的
  checkpoint 快照此前持续把旧的审批中断并入自身，因此审批卡片与输入锁定一直保留到页面重新挂载。
  每个中断快照现在携带读取顺序元数据，比实时流与历史读取都新的已完结元数据获取会取代它们；当历
  史与元数据读取重叠且不一致时，一次去重的元数据重取会解决分歧，同时可能的新暂停保持可见。([#9502])

- **客户端：** 通过内嵌的 `DeerFlowClient.update_skill()` 切换技能时，现在会发布共享的技能缓存
  重置标记，因此共享配置目录的对等 Gateway 进程会停止提供先前的启用状态。Gateway 路由与
  `install_skill()` 此前已发布该标记；内嵌切换此前只废弃其自身进程的缓存，让每个对等进程在重启
  之前都持有过期的技能列表。重置作用域与本地失效一致：PUBLIC 技能是全局的，CUSTOM 与 LEGACY 是
  用户级的。本地刷新失败时仍会以 `local_cache_invalidated=False` 发布，因此发布者会在其下一次查
  找时自行应用重置。本地失效与发布现在位于与 `install_skill()` 共享的辅助函数中。([#9301])

- **调度器：** 停止调度器不再会复活轮询器或让派发租约被搁置。在 `start()` 等待启动恢复期间调用
  的 `stop()` 此前不会设置其停止标志，因此启动流程会继续清除该标志，并在一个已被要求停止的服务
  中生成轮询器；启动恢复现在在启动锁下串行化，并由关停代际护栏隔离，而在 `stop()` 超时后仍在收
  尾的轮询器会在新轮询器启动之前被等待（上限五秒）。轮询期间的关停不再派发已认领批次的剩余部
  分，从未启动的已认领任务会立即释放其派发租约，因此对等调度器实例或一次重启无需等待
  `lease_seconds` 过期即可运行它们。`release_dispatch_lease()` 也只从瞬态的 `running` 状态恢复
  状态，因此租约释放不再能覆盖并发手动试运行留下的更新的暂停或终态状态。([#9305])

- **运行时：** 已完成的 lead 智能体与中间件模型调用现在计入 `llm_call_count`，即使 provider 未
  报告 token 用量。`RunJournal.on_llm_end` 此前只统计 token 总数为正的调用，因此第二次回答不带
  用量的运行会在运行详情中只显示一次调用，并把第一次调用的 token 复用为整个运行的成本估算。没有
  报告就结束的调用按每个 LangChain run ID 计数一次，并在该模型的 `token_usage_by_model` 桶下标
  记为 `missing_usage_calls`；Console API 对受影响运行的成本以及包含缺失报告的成本总额返回
  `null`，而显式的零会被视为已知用量并保留估算。失败的调用、错误回退响应与不带用量的空停止回复
  仍不计数。稍后的用量报告会应用到同一次调用而不重复计数，即使回答与其用量分属不同的
  generation；不带模型名称的正报告会复用该调用此前已见到的名称。文档见
  `docs/guide/workspace.md`。([#9344])

- **运行时：** 历史时长查询不再在长线程上对每个运行发出一条查询。`_load_run_durations` 此前为最近页面之外的每个 run id 单独调用一次
  `run_manager.get`；现在它通过 `get_many_by_thread` 以 500 个为一块获取，在较旧的 SQLite 构建上限制 `IN` 参数列表长度，并把逐运行
  的往返合并为少数几条批量查询。([#9485])

- **网关：** 在运行开始之前被拒绝的排队输入现在可以被再次移除。准入前失败的派发——忙碌的线程、待
  定审批、不可用的审批模式或不再位于已配置允许列表中的模型——此前会把输入卡在 `dispatching`；调
  度器现在会补偿已知的准入前拒绝，在每一次派发尝试都被确认失败之后，输入带着完好的文本与文件回
  到 `not_applied`，因此可以重试或移除。重叠的重试会跟踪 `dispatch_claims`，因此一个调用方的拒
  绝不会重新打开另一个调用方仍在准入的输入；不确定的尝试保持 `dispatching`，以便重试与原始运行
  对账，而拒绝绝不会释放正在发布的附件。文档见 `backend/docs/API.md`。([#9506])

- **批处理：** SQLite 部署不再把子智能体启动到超出批量的 `max_running_items` 上限。认领路径在对 SQLite 不加锁的读取中统计 `leased` 与
  `running` 项，因此对端可能在计数与认领更新之间抢走最后一个运行槽位；认领更新现在会在租借条目之前用计数子查询复查上限。([#9466])

- **前端：** 切换到要求思考或不支持思考的模型不再覆盖已保存的聊天模式，因此回到兼容模型时会恢复
  偏好的模式与推理努力，包括从侧边栏切换聊天时也是如此。模型特定的限制现在会解析成一个与持久化
  偏好分开保存的每次运行快照，因此无关的设置编辑不再把当前聊天解析出的模式写入浏览器存储，在对
  话框中挑选模型也只记录模型本身。在选择 effect 刷新之前按下 Enter 会随消息发送已解析的模型、模
  式与推理努力，而不是推迟提交。文档见 `docs/guide/subagents.md`。([#9497])

- **前端：** 当 Steer 中断一个正在运行的委托时，子任务卡片会保住其结果与 token 用量。结果此前在
  Steer 消息之后到达，而它们的待定槽位却位于该消息之前，过早的历史去重会丢失原始位置，因此重新
  打开的聊天会对已完成的任务显示 “Subtask failed” 与 “No usage returned”。每张卡片现在同时以派
  发消息 ID 与工具调用 ID 作键，并与自己的结果、最终状态与 token 计数配对，在任务乱序完成时仍保
  持在 Steer 消息上方，且不再会被过期的待定 checkpoint 覆盖。复用同一工具调用 ID 的派发保持各自
  独立的卡片，并省略无法归因到其中某个派发的实时更新；在更早的消息加载期间，未匹配的标题以
  “Loading...” 保持可见，重连会让派发与其待定消息保持在一起。步骤回填会在任务完成时刷新不完整的
  历史。文档见 `docs/guide/subagents.md`。([#9494])

- **智能体：** 上下文预算裁剪不再在每次丢弃之后重新统计整个幸存历史。裁剪循环此前在模型调用路径
  上为每个被丢弃的单元重建并重新统计幸存消息，因此冗长且工具繁多的历史为每次丢弃支付一次完整计
  数：16K 窗口、每轮 32 次工具调用时，平均每次被裁剪请求耗时 29.7 毫秒。未缩放的 LangChain 计数
  器现在直接减去每个被丢弃的单元，内置的按用量缩放计数器利用规模上的原始计数下界跳过必然不命中
  的情况（当报告消息退出历史时重置），而自定义计数器仍接收完整的幸存列表。在 5,400 例的差分比较
  中裁剪决策保持完全一致，被裁剪请求的中位开销现在约为 4-6 毫秒。([#9498])

- **智能体：** 并行调用缺少 ID 时，未命名的工具结果不再挤占已命名结果的位置。在一个重放回合中
  有两个无 ID 调用（`bash`、`ls`）时，一条未命名的列表输出若排在名为 `bash` 的结果之前，会按位
  置占用第一个调用，因此模型看到列表挂在 `bash` 之下、而一个中断占位符挂在 `ls` 之下。中间件
  现在先为本回合的每个已命名结果预留一个调用，再把未命名结果分配到剩余槽位；数量或名称冲突时
  保留歧义占位符。修复后的历史也能在 Responses 链式调用下重放：请求保留首个变化之前的最后一
  个有效 continuation ID 并重放修复后的后缀，格式错误的 `response_metadata` 在请求副本上被归一
  化，存储的消息保持不变。文档见 `docs/guide/context.md`。([#9410])

- **模型：** Codex Responses 的拒绝现在保持可见并结束该轮。已完成的拒绝此前在解析时被丢弃，消息看起来为空，进而进入空响应重试循环。`CodexChatModel` 现
  在把非空白的 `refusal` 分片按原始顺序保留为助手文本，把解释存入 `additional_kwargs["refusal"]` 并设置
  `finish_reason: refusal`，使该轮以解释结束而不是重试。新增的 `CodexRefusalDetector` 加入默认的安全终止集合，并抑制同一拒绝帧中返回的工具调
  用；显式设置 `safety_finish_reason.detectors` 列表的部署必须把该类加入列表才能保留这层保护。空白或畸形的 refusal 分片仍会被忽略。
  `backend/docs/CONFIGURATION.md` 与 `config.example.yaml` 记载了该检测器。([#9473])

- **社区工具：** Browserless 的 `web_fetch` 与 `web_capture` 在 Browserless 自身失败时保留提供
  商的 HTTP 状态。抓取时的 429 或截图时的 503 此前产生正确的错误文本，却没有状态证据，因此工具
  结果分类器报告 `error_type: unknown`，智能体无法区分认证失败（401）、速率限制（429）与瞬时故
  障（503）。客户端现在把提供商失败作为携带状态的字符串返回，两个工具会在 4xx 与 5xx 响应时把它
  传给既有的 `deerflow_http_response` 工件；仅引用状态的普通错误字符串仍不带证据，成功的渲染仍
  报告目标页面的状态。文档见 `docs/guide/context.md`。([#9329])

- **智能体：** 在已开始的流内部报告的 Anthropic 错误现在会被重试。Anthropic 以 HTTP 200 应答，
  随后以 SSE `error` 事件（`overloaded_error`、`api_error`、`rate_limit_error`）报告失败，SDK 则
  抛出 `status_code == 200` 的 `APIStatusError`。中间件把该 200 读取为失败的状态码，将错误归类为
  不可重试，因此轮次在一次尝试后结束。状态提取现在忽略 400-599 之外的值，Anthropic 的服务端类型
  映射到 OpenAI `server_error` 旁边（`api_error` 映射到 500，`overloaded_error` 映射到 529），因此
  它们作为瞬态错误重试、计入熔断器，并馈入子智能体批次的故障连击。流内的 `rate_limit_error` 也会
  重试，`authentication_error` 归类为 `auth`，而 `invalid_request_error` 等其他类型保持不可重试；
  HTTP 413 的 `request_too_large` 现在归类为上下文溢出。文档见 `docs/guide/configuration.md`。([#9030])

- **批处理：** 列出线程的子智能体批量时，现在用一条分组查询统计条目，而不是每个批量一条查询。`list_by_thread` 此前为页面上的每个批量执行单独的条目计数语句，因此工作区
  的批量面板——每 2 秒轮询一次——为 20 个批量的一页会发出 21 条查询。计数现在按属主作用域的一页做一次分组聚合计数，并以 500 个批量 ID 为块切分，以保持在 SQLite
  的绑定参数上限之内；排序、零计数与属主作用域均不变，非空页面代价为两条查询，空页面为一条。在本地 PostgreSQL 上，含 20 个条目的 20 批量页面从 21 条查询、
  P50/P95 13.80/24.56 ms 降到 2 条查询、3.36/5.29 ms，含 20 个条目的 100 个批量从 60.00/67.92 ms 降到 5.89/7.66
  ms。([#9471])

- **沙箱：** 沙箱枚举失败不再被误当作空集群。本地 Docker 与 Apple 容器后端以及远程 provisioner
  客户端上的 `list_running()` 在枚举本身失败时——`docker ps` 非零退出、子进程超时、inspect 失
  败、受限模式策略探测失败，或 provisioner 传输错误或载荷格式错误——会返回 `[]`，孤儿调和把这
  一点读成“不存在任何容器”的证明，从而清空每一个恢复宽限计时器。真实的孤儿随后会在一个租约
  TTL 之后（默认 120 秒）被收养或替换，而反复失败可能无限期推迟恢复。现在只有成功的枚举才返回
  `[]`；其他任何情况都会抛出异常并跳过该 tick。失败的 tick 在返回前还会复查所有权，因此在 peer
  重新发布其租约之前启动的计时器不再能在 peer 仍在服务的容器上过期；计时器以容器世代
  （`SandboxInfo.generation`）为键，因此重建的容器不会继承已耗尽的计时器；无法应答的属主存储会
  暂停计时器，而不是让它在无人观察的故障期间继续计时。provisioner 的 `GET /api/sandboxes` 在
  Pod 读取或容量巡检失败时，以机器可读的 `error_code`（例如 `pod_inspect_failed` 或
  `pod_metadata_invalid`）返回 500，而不是具有误导性的空列表；404 的 Pod 仍是确认的不存在，
  Gateway 警告只复制经过校验的 `error_code` 与 `sandbox_id`。Redis 属主存储把损坏的租约值报告
  为 `OwnershipBackendError`，而不是从调和线程泄漏 `UnicodeDecodeError`。只有配置了跨进程属主
  存储（Redis，或由流桥接配置派生的存储）的部署才会装配这些计时器；内存存储从不装配。
  `docker/provisioner/README.md` 记载了失败关闭的列表行为与运维恢复。([#9360])

- **模型：** 拒绝函数参数中根级 `oneOf` 的 OpenAI 兼容端点，不再在首个模型轮次之前就拒用 `str_replace` 工具。该工具的 schema 把单次编辑与批量编
  辑的互斥表达为顶层 `oneOf`，而某些端点会以 HTTP 400（`invalid_function_parameters`）回应这一声明，因此绑定沙箱工具后连一句普通的
  “Hello” 都会失败。`GuardedChatOpenAI` 现在在构建请求时只从 `str_replace` 声明中丢弃该根级 `oneOf`，同时覆盖嵌套的 Chat
  Completions functions 与内联的 Responses 工具。护栏只修改声明的副本。审批提示、运行时校验和 Gemini 保留完整的 schema，其他工具与嵌套约束
  不受影响，沙箱在执行时仍会拒绝混合或不完整的编辑。工厂还改为按解析后的类身份选择护栏，而不是精确匹配 `langchain_openai:ChatOpenAI` 这一 use 字符串，从
  而覆盖 `langchain_openai.chat_models` 与 `chat_models.base` 导入路径，同时不干扰自定义子类。([#9453])

- **运行时：** `run.end` 现在由所属的 run worker 发布一次，而不再由根图回调发出。只要根图调用结束，`RunJournal.on_chain_end` 就会写入一
  条带 `metadata.status: "success"` 的 `run.end`，但 Gateway 运行在此之后可能以不同方式收尾——goal continuation 会再次调
  用根图，交付校验可能把运行判为失败，终结处理也可能失败——因此事件流会显示多条都声称成功的 `run.end` 帧，而没有一条是权威的。Journal 现在只捕获最新的根输出，而
  worker 会在终态确认期间、即持久的 RunRow 终态提交与 Journal 排空之后，发布唯一权威的 `run.end`：`metadata.status` 反映已确认的结果
  （`success`、`error`、`interrupted` 或 `timeout`），内容为最新捕获的根输出（未捕获时为空对象），且 run 作用域的 put-if-absent
  会在重试之间保留第一帧。处于暂停（`waiting_for_input`）状态的运行在其恢复落定之前不发布任何内容，被栅栏拦下或已丢失的 worker 不发布任何内容，发布失败只记录日志
  而不回滚 RunRow；`RunRow.status` 仍是生命周期状态的权威。`contracts/run_event_stream_contract.json` 与
  `backend/docs/RUN_EVENT_STREAM.md` 记载了新的生产者与状态枚举。([#9413])

- **模型：** Claude 配置不再让每个使用工具的轮次都以 HTTP 400 失败。沙箱 `str_replace` 工具的 schema 带有根级 `oneOf`（为支持 JSON
  Schema 组合的 provider 加入的单次编辑与批量编辑互斥），而 Anthropic 的 Messages API 会拒绝任何带顶层 `oneOf`、`anyOf`、
  `allOf` 或 `not` 的 `tools[].input_schema`，因此仅绑定默认沙箱工具就足以让轮次在运行之前中止。新增的 `GuardedChatAnthropic`
  包装器——`ClaudeChatModel` 现在继承自它——在 `bind_tools()` 与请求序列化两处，对浅拷贝的对象型 input schema 剥除这些根级组合器，因此嵌套
  约束（`new_str` 下与每个 `edits` 条目下的 `not` schema）、Anthropic 内置的服务端工具以及提示缓存 `cache_control` 断点都得以保
  留，调用方自有的工具字典不受影响。模型工厂会把解析出的任何 `ChatAnthropic` 类路由到该护栏，因此托管与向导式 Claude profile，以及直接的
  `langchain_anthropic:ChatAnthropic` 与 `langchain_anthropic.chat_models:ChatAnthropic` 配置都被覆盖。
  Gemini 和运行时校验仍使用完整的 schema。`GuardedChatOpenAI` 会单独移除发往 OpenAI 的请求中
  `str_replace` 的根级 `oneOf`。
  以元组而非列表到达护栏的工具集合现在也会被清洗：`bind_tools()` 与 `_get_request_payload()` 中的
  `isinstance(..., list)` 检查此前会跳过它们，因此绑定的 `str_replace` schema 仍可能携带根级 `oneOf` 并
  以同样的 HTTP 400 让该轮失败。([#9442], [#9467])

- **运行时：** 批次唤醒现在会启动一个新的 Goal 轮次，而不是复用等待中的 Goal 的上一轮次。当一个
  已完成的批次唤醒处于 `external_wait` 的 Goal，且唤醒轮次只以工具结果结束——因为批次工具自身提
  交了下一个批次——worker 仍会评估等待前的助手回复，这使批次工具再次运行，并把第二个
  continuation 花在同一结果上。唤醒现在携带 goal-continuation 标记，因此仅含工具的轮次会跳过评
  估、不消耗 continuation 配额，且 Goal 在剩余预算内保持 `external_wait`，等待下一个完成的批
  次。([#9348])

- **智能体：** 模型回复中仅有的工具调用全部解析失败时，运行现在会以可见的错误结束，而不是悄然的空成功。当最后一条 AI 消息既无可执行的 `tool_calls`、又无可见文本、且带
  有至少一个无效工具调用时，`DanglingToolCallMiddleware` 会把该消息标记为错误回退，附上固定的 “malformed tool call” 提示，lead 运行
  worker 会以该错误结束运行，子智能体执行器也将任务记录为失败，而不是 `No response generated`。无效调用仍留在消息上，因此下一个请求仍会收到用于恢复提示的
  `ToolMessage`；畸形的 `ask_clarification` 会得到同样的错误，因为没有任何问题送达用户。([#9427])

- **技能评审：** 技能包评审不再把 ZIP 目录条目计入 `max_files` 限制，本地目录读取器也在符号链
  接条目超出限制时立即停止遍历。携带显式目录条目的压缩包曾被误标为 `too_many_files` 并被截断，
  把真实文件从快照中丢掉；而目录读取器在遇到符号链接条目之后会越过限制继续扫描，并为每个剩余
  的符号链接记录一条重复的 `too_many_files` 错误。([#9408])

- **技能创建器：** 描述优化器在评估开始之前就拒绝 `--eval-set` 中重复的查询文本。结果以查询文
  本为键，包括优化器拆分留出（held-out）分数时也是如此，因此同一提示出现两次可能同时落入训练
  划分与留出划分；针对重复试验，`run_loop.py` 现在以一条指向 `--runs-per-query` 的解析器错误退
  出。文档见 `docs/guide/skills-and-tools.md`。([#9405])

- **GitHub：** 铸造 GitHub App 安装令牌时，不再在事件循环上构建后备的 `httpx.AsyncClient`。默认的冷缓存与刷新路径此前内联构建客户端，而
  HTTPX 会在构造期间同步初始化其 SSL 上下文并加载 CA 证书包，阻塞与 API 请求、SSE 流和渠道工作共享的循环。现在客户端改在工作线程中构建；如果调用者在构造期间被取消，
  辅助函数会等 worker 结束，关闭迟到构建出的客户端，并保留原始的取消。([#9412])

- **沙箱：** AIO 沙箱孤儿调和不再在收养认领失败、对不兼容沙箱的销毁认领失败、本地拆除预留失
  败、认领后的本地跟踪跳过或延迟的 Docker 拆除尝试之后，保留已耗尽的恢复宽限计时器。此前过期
  的 `_unowned_since` 计时器会在这些结果中存活下来，因此在属主存储丢失其键之后的一次后续调和，
  可以以零宽限收养或销毁存活 peer 的容器，而不是等待一个全新的 TTL。宽限判定现在以每个 id 的纪
  元（epoch）为围栏：在属主读取进行中观察到的重置会使暂停中的判定失效，而不是用陈旧的观察重新
  播种它；同一 id 的并发判定被串行化；任何失败的尝试都会丢弃计时器，使下一轮从全新的宽限开始。([#9368])

- **网关：** Gateway 现在会在关停时先排空在途运行，再冲刷并关闭记忆后端。`langgraph_runtime`
  提供幂等的 `drain_runs` 回调，lifespan 在暂停扩展系统观察之前于取消屏蔽下等待它，因此当记忆
  队列被快照时仍在收尾的运行，不会再因其永不触发的去抖计时器而丢失被动更新。待处理与运行中的
  运行会在五秒的排空预算内被取消并等待；超出该预算的运行产生的更新仍是尽力而为，未完成的冲刷
  会记录其预算而不是宣称超时。忽略该回调的调用方仍会在上下文退出时排空运行。文档见
  `docs/guide/memory.md`。([#9364])

- **lark：** Lark CLI、受管技能包或本地 AIO 运行时的升级失败，不再让 Gateway 与运行中的沙箱处
  于不同版本。每个组件此前都由一次独立的重命名来替换，因此第一次移动之后的错误——或 Docker 沙
  箱在运行时目录被换掉的瞬间挂载了它——可能让运行中的沙箱留下空挂载或混合挂载，即使 Gateway 已
  把安装报告为就绪。共享安装目录的 Gateway worker 现在串行化安装，在发布之前暂存并校验受管的
  CLI、技能包与 AIO 运行时——技能 manifest 最后——并在发布失败时回滚每一个已完成的移动，恢复
  三者的上一版本。本地 AIO 运行时保持其挂载目录原位不动，并原子替换每个可执行文件，因此在途命
  令会在旧二进制上跑完，沙箱无需重启即可换用升级或降级的 CLI；首次安装失败仍可能留下空挂载点，
  同一沙箱会在重试时填充它。在 POSIX 上，Gateway 临时授予其受管目录属主写权限，并在成功或回滚
  之后恢复其权限模式。文档见 `docs/guide/skills-and-tools.md`。([#9385])

- **MCP：** 冷启动的已提交 MCP 配置交接不再把预先存在的共享重置标记留成未记录状态——后者会在
  下一次查找时废弃全新的会话池。当没有本地部署状态的 worker 提交一次 `extensions_config.json`
  写入时——或在认领之前惰性初始化器仍在解析配置时这样做——`_plan_committed_mcp_reconciliation_locked`
  只记录已应用的修订版本，而不记录磁盘上 `.mcp-cache-reset.json` 标记的签名，于是下一次
  `refresh_mcp_cache_if_active()` 或 `get_cached_mcp_tools()` 会在没有配置变化的情况下看到一个
  未被记录的标记，错误地触发 `_RECONCILE_FULL` 并重置池，杀掉存活的 `personal` 域与持久任务
  stdio 会话。冷交接现在像 `initialize_mcp_tools()` 一样收养该标记，在纪元安装之前读取它，因此
  其后发布的更新标记绝不会被吞掉；并且取代任何认领前的初始化器，使其无法恢复并用陈旧配置覆盖
  已提交的纪元；peer 此后发布的重置标记仍像以前一样重置池。([#9369])

- **工作区：** 在运行结束的工作区记录的两次扫描之间被编辑的文件，不再产生带空 diff 的
  `modified` 事件。`record_workspace_changes` 此前从其元数据扫描挑出变更路径，然后只为这些路径
  读取文本，因此落在两次扫描之间的编辑会让第二个快照得到新哈希却没有文本：事件把该文件报告为已
  修改、新增与删除行均为零且没有 `diff_unavailable_reason`，让用户没有任何可审查的内容。记录现
  在只对仍可针对两个快照做文本 diff、且缺少后一快照文本的变更路径重新扫描——删除、二进制、大文
  件、敏感与符号链接变更从不触发——并把新发现的路径并入所选集合；如果写入仍在到达，最后一次扫描
  会对照基线选择已变更且可 diff 的路径，而不是过期的列表。工作量仍以三次文本扫描为界，每个被丢
  弃的快照都会在下一次构建工作区文本另一副本之前释放，正常路径仍使用一次元数据扫描与一次选定文
  本扫描。([#9335])

- **模型：** 原生 Gemini `str_replace` 声明现在也在工具以序列化函数字典的形式到达时生效。
  `GeminiChatModel` 此前仅按 Python 对象同一性识别 `str_replace_tool`，因此当同一工具以 OpenAI
  函数字典的形式——两种输入形态都接受——到达 `bind_tools` 或请求级 `tools` 列表时，它会落入通
  用 schema 转换：Google SDK 丢弃 `oneOf` 与 `additionalProperties`，发送只要求 `path` 的声明，
  这让 Gemini 提议带有无效 single/batch 组合或完全无有效形态的编辑调用。DeerFlow 随后拒绝这些
  调用，浪费一次模型/工具轮次，并让序列化调用方获得的护栏弱于原始工具调用方。检测现在也会匹配
  名为 `str_replace` 的字典（顶层 `name` 或嵌套的 `function.name`），并把两种形态都映射到现有的
  原生声明（带 `parameters_json_schema`），对绑定的工具与请求级工具一视同仁。([#9382])

- **前端：** 因等待用户输入而暂停的运行，在用量页面上显示的是 “Waiting for input” 而不是
  “Other status”。运行历史表格此前没有 `waiting_for_input` 状态的标签，因此等待回复的运行与无
  法识别的状态无法区分。该标签以英文与中文两种语言添加；无法识别的状态仍显示 “Other status”。([#9371])

- **智能体：** 调用方提供的名为 `todo_reminder` 的消息现在能在上下文压缩中幸存。压缩此前会把每
  个带该名称的 `HumanMessage` 当作过期的 todo 快照丢弃，但调用方可以发送重用该名称的普通消息，
  因此这类消息会同时从摘要与保留的历史中消失——当它是最新一轮时更是直接丢失用户的请求。压缩现在
  只过滤中间件渲染的提醒，经由新的 `is_todo_reminder_message()` 谓词：带来源标记的当前格式，或
  可识别的标记出现前的渲染（截断的块内布局，仅在 `hide_from_ui` 缺失时接受）。携带有效
  `human_input_response` 的隐藏人工输入回复、把 `hide_from_ui` 设为 `false` 的可见消息以及带不
  受信任标记的消息都保留为对话历史，而未标记的旧版提醒仍被移除，因此新的提醒不会在它旁边堆叠。
  文档见 `docs/guide/context.md` 与 `backend/docs/summarization.md`。([#9314])

- **技能：** 图像生成与视频生成技能脚本不再把 UTF-8 BOM 作为提示词的一部分发送给 provider。
  两者此前都以普通 `utf-8` 读取提示词文件，因此由 Windows PowerShell 的
  `Set-Content -Encoding UTF8`（会在文件开头加 BOM）保存的提示词，会把一个多余的 `U+FEFF` 作为
  图像或视频提示词的首字符送达。读取器现在使用 `utf-8-sig`，它会消费可选的 BOM，同时保持普通
  UTF-8 不受影响。([#9146])

- **客户端：** `DeerFlowClient.get_thread()` 在目标更新共享同一时间戳时保持其写入顺序。目标写入
  会把父级的 `ts` 盖到自己的检查点上，因此快速的 `set_goal` / `clear_goal` 序列会产生时间戳完全
  相同的检查点，仅按 `ts` 排序可能以与写入不同的顺序返回它们——例如被清除的目标排在其所替换的目
  标之前。排序现在在平局时改用按时间有序的 `checkpoint_id`，因此 `get_thread` 按目标变化发生的
  顺序重放它们。文档见 `backend/docs/runtime-guidance-details.md`。([#9337])

- **lark：** Lark 集成的安装现在遵循所安装 CLI 的技能清单，而不是硬编码的 27 技能列表。固定列
  表曾默默跳过 `lark-meeting`——某些 CLI 发布版本的旧技能依赖它；而自 CLI v1.0.100 起，由于发
  布版本移除了遗留技能，安装会直接失败。在线安装现在从选定的二进制读取 `lark-cli skills list`，
  使用经过清理、不含用户凭据的临时 profile，并在压缩包包含该清单之外的技能时拒绝它。离线预置
  安装在不联系 GitHub 的情况下发现压缩包自带的 `lark-*` 技能，仍要求 `lark-shared`，并校验每个
  技能声明的 `metadata.requires.skills` 依赖。两条路径都把技能清单记录进安装 manifest，设置页
  的状态由此得出预期数量与每个用户的启用状态，而不是来自过时列表。文档见
  `docs/guide/skills-and-tools.md`。([#9379])

- **持久化：** 当文件的 size 与 mtime 保持不变时，受管子智能体定义的编辑不再被漏掉。文件存储的
  缓存签名此前只对 `(name, mtime, size)` 取哈希，因此恢复 mtime 或保持相同长度的编辑会一直提供
  旧定义，直到再次更改或重启；签名现在会对每个文件的内容取哈希而不解析它们。注册表还会在文件与
  SQL 存储上通过一次原子 `snapshot()` 同时读取目录及其缓存 token——此前 `signature()` 与
  `list()` 分开运行，因此在这两次调用之间被编辑的定义可能以新 token 被缓存——而一秒的 TTL 复查
  仍保持为廉价的仅签名查询。([#8991])

- **运行时：** 按模型的 token 用量在把每次调用的提示词缓存命中计入该模型的桶之前，将其上限设为
  该调用的输入 token。有些 provider 报告的 `cache_read` 大于该调用的 `input_tokens`；lead 智能体的
  journal 与子智能体 token 收集器此前会原样累加该报告数字，因此一次这样的调用就会虚增
  `token_usage_by_model`，并使控制台仪表盘的合计及其缓存感知成本估算对该模型之后的所有调用都
  产生偏差。报告为负的命中会被丢弃。文档见 `docs/guide/workspace.md`。([#9207])

- **智能体：** 上下文预算裁剪现在会保留注入的上下文，并找到真实的轮次边界。裁剪器此前只保护
  最后一条 HumanMessage 之后的消息，因此隐藏的注入块——记忆、回复语言偏好、durable context——
  被算作可丢弃的历史，而任何隐藏的 HumanMessage（工具批次之后的 durable-context 更新、瞬态的
  框架提示、Save Agent 命令）都可能劫持轮次边界，使调用方的真实问题及其工具结果面临被丢弃的
  风险。注入块现在被固定，只保留与压缩所抢救的相同的可重建 durable 尾部，因此被取代的 durable
  块仍会随更早的轮次一起裁剪。轮次现在从调用方的输入开始：问题之前发送的引用与 sidecar 上下文
  与它留在同一轮，尾部的 `progress_hint`/`loop_warning`/`budget_warning` 提示不会移动边界，而复用
  提示名称的调用方消息仍会开启新轮次。`ContextBudgetMiddleware` 与 `LLMErrorHandlingMiddleware`
  在 `release_policy_parameters` 中宣告 `preserve_injected_context_v1` 裁剪策略，改变了装配指纹。
  文档见 `backend/docs/summarization.md`。([#9199])

- **脚本：** 新近要求 uv extras 的延迟配置升级现在会在同一次启动时生效：在 `serve.sh` 启动期间
  运行 `scripts/config-upgrade.sh` 之后，会再次检测 extras，并在其发生变化时重新同步 backend，而
  不是等待下一次依赖同步。当宿主 backend 环境缺少模块时，`config-upgrade.sh` 会以
  `ERROR: Backend Python environment is missing '...'` 加上要运行的命令
  （`cd backend && uv sync --locked`）失败，而不是输出 traceback。文档说明 `make config-upgrade`
  会复用已同步的宿主环境，因此没有 `backend/.venv` 的纯 Docker checkout 必须先同步它。文档见
  `backend/docs/CONFIGURATION.md`、`docs/guide/deployment.md` 与运维和故障排查指南（英文与中文）。([#9073])

- **渠道：** 在 Discord 的 `mention_only` 模式下，机器人启动的任何线程中的消息无需提及即可继续
  路由到其对话，即使在更新的提及为该渠道打开了另一个线程之后，甚至在 Gateway 重启之后也是如此。
  机器人是它创建的每个线程的已记录所有者，因此在线程存储仅保留每个渠道最新线程的情况下，更早的
  线程仍可被识别；恢复的映射无论其所有者是谁都会继续路由——例如在机器人 token 更换之后——而由人启
  动的线程仍需要提及。文档见 `docs/guide/im-channels.md`。([#9306])

- **Provisioner：** `SKILLS_PVC_SUBPATH_TEMPLATE` 现在在启动时校验，而不是在首次沙箱创建时。使
  用 `{user_id}` 或 `{thread_id}` 之外的占位符、转换或格式规格或字面花括号的模板，或渲染为绝对
  路径或含 `..` 段的路径的模板，现在会让 Provisioner 在启动时停止，并给出指明该变量与具体问题的
  错误；此前这类模板只会在构建第一个 Pod 时才暴露。即使 `SKILLS_PVC_NAME` 为空，校验也会运行，
  因此过期配置会快速失败。文档见 provisioner `README.md` 的环境变量表。([#9340])

- **沙箱：** 在带交互式网络允许列表审批的本地 AIO 沙箱中，一条失败的 `docker exec` 代理命令不再
  使整个运行失败。三个策略辅助函数（`pending`、`deny-pending`、`decide`）经过同一条命令路径，该
  路径捕获 `TimeoutExpired`、`OSError` 与 `ValueError`——包括客户端提供的请求 ID 中的 NUL 字节——
  并记录一条绝不回显命令行的警告，因此请求 ID 不会进入日志；调用方将其当作非零退出（`[]`/
  `False`/`False`）处理，下一次工具调用会重试。网络审批卡片不再替换呈现它的工具结果：卡片被合并
  进该消息，保留其 id、`tool_call_id`、内容与工件，因此已成功的命令不会被重复；待处理的澄清会把
  轮询推迟到下一次工具调用，而无法确认的审批会报告它可能已过期或已被应用，同时仍然失败关闭。([#9322])

- **语音输入：** `POST /api/voice-input/transcribe` 现在会在加载配置之前检查身份验证与
  `runs:create`。FastAPI 此前把配置当作路由依赖、先于权限装饰器解析，因此未认证或未授权的请求仍
  会触发配置加载，并可能看到其脱敏的 503 失败而不是 401/403；配置现在在权限检查之后于工作线程中
  加载，保留了重载与既有的 503 处理。转写请求还会针对 HTTPX 配置的 `base_url` 发往固定的相对路
  径 `audio/transcriptions`，因此带嵌套 API 前缀（如 `https://host/service/v1/`）的
  `voice_input.base_url` 不再把斜杠翻倍；重定向保持禁用，请求与响应格式不变。([#9310])

- **批处理：** 持久批次前置项失败时，现在会在同一事务中使其未启动的后代失败，从而关闭手动重试可
  能运行依赖图已宣告失败工作的窗口。后代此前只会在下一次认领轮询时被标记为失败，因此一个失败并
  在该轮询之前被手动重试的前置项会让其下游条目保持 pending，随后成功的重试便启动了它们。传播现
  在也在批次暂停期间以及以最终失败告终的 provider 中断重新入队之后运行。仅重试前置项仍会让已经
  失败的后代保持原样——想运行的每个被阻塞条目需要逐个重试；`backend/docs/BATCH_CONTINUATION.md`
  记载了该规则与暂停批次的升级路径。([#9346])

- **运行时：** 不带新用户输入启动的运行不再把更早的检查点提示词记作自己的 `llm.human.input`。
  worker 唤醒或纯命令恢复此前会从整个模型提示词向后遍历，跳过其隐藏更新并把上一轮的问题记录到新
  运行上，因此该运行的消息历史会显示过期的提示词，`first_human_message` 与 `message_count` 也把
  它计入。日志现在接收该运行被接纳的输入消息，只记录消息 ID（或 `DynamicContextMiddleware` 生成
  的 `X__user` 副本）属于该输入的提示词；以原始或无键输入直接调用 harness 时保留先前的发现行
  为。在首次模型调用之前暂停的运行——包括经固定检查点校验、在没有中断负载的情况下结束的静态断
  点——会在收尾阶段记录一次其被接纳的提示词，因此被暂停的运行仍然拥有自己的问题。事件名称、类别
  与负载模式不变，已存储的历史不受影响；`backend/docs/RUN_EVENT_STREAM.md` 与事件契约记载了更窄
  的生产者规则。([#9299])

- **协调器：** 父对话现在可以直接回答 worker 待处理的文本澄清，而不只是排队一个修订。
  `get_background_task` 与 worker 更新事件为待处理的文本澄清新增
  `pending_input.reply_to_execution_id`，把该 ID 传给 `send_task_followup` 会带着答案恢复暂停的
  worker，而不是追加一条收件箱条目；`waiting_for_clarification` 检查点会先取该答案再处理排队的
  修订，重放同一答案是幂等的，而针对非文本暂停（表单、工具审批）或已改变的暂停的答案会以 409
  拒绝并留在 worker 中。较旧的澄清暂停仍会取下一条收件箱条目作为答案，且一旦输入已排队，之后的
  回复不能插到它前面。lead 提示词指示智能体从问题中复制该 ID，并把表单与审批留给用户；文档见
  `backend/docs/task-coordination-state.md`。([#9298])

- **协调器：** 在运行开始前，若恢复 worker 的请求被拒绝，残留的 `admitting` 记录可能导致系统找不到待审批请求，用户也无法重新提交。
  遇到 `hitl_approval_disabled` 等冲突时，Gateway 现在会删除该记录，允许调用方重试。后台恢复时，系统仍可使用轮换后的授权重试同一请求。([#9262])

- **运行时：** 更新目标时，worker 会先读取从检查点还原的完整状态，再发布 SSE `values` 事件。这样在增量模式下可以保留聊天记录，
  序列化器也能正常过滤隐藏图片。如果无法还原状态，worker 会跳过该事件。([#9264])

- **智能体：** 复用的 tool-call id 现在与发出它的那个轮次的结果配对，而不是把它喂给更早的被中断调用。有些 provider 让每个响应的调用都从 `call_0` 开始编号，而
  `DanglingToolCallMiddleware._build_patched_messages` 曾把已存储的结果按 id 在整个历史范围内排队，并按 `AIMessage` 顺序发放，因此当运行在其工具运行
  期间被停止时，悬空的较早调用会消耗下一轮次的结果：真正产生该结果的调用被当作已中断展示给模型，每次重试都把错位再向后挪一轮，直到压缩移除被中断的调用才结束。结果现在按轮次分配：一个结果回答发出其 id 的最近一条前置
  `AIMessage`（不同工具复用同一 id 时以工具名称决出）；对已回答调用的重复结果会从请求中丢弃，而不是挪到更早的调用；延迟到更晚轮次才出现的结果仍会与其自己的调用重新编组；在任何带其 id 的调用之前存储的
  结果会与之后第一个发出该 id 的调用配对——规则 `pair_tool_call_results` 与子智能体上下文快照早已如此应用。只有发给模型的请求改变，持久化状态不受影响；
  `docs/guide/context.md` 写明了这一配对规则。([#9261])

- **智能体：** 当没有更早的委托可以关闭时，委托对账不再扫描先前轮次的历史。`DurableContextMiddleware` 会在每次模型调用前后检查未完成的委托，而在新用户轮次上的每次检查都会复制先前历史并遍
  历它——包括两次 tool-call/result 配对扫描——之后才发现没有要对账的内容，因此即使委托账本为空，一个 51 次模型调用的轮次也要对约一千条先前消息运行 102 次对账扫描。
  `_close_delegations_left_by_earlier_runs` 现在会在切片并配对历史之前，先过滤有界的委托账本（上限 50 条）中来自其他运行的 `in_progress` 条目：当账本为空、只
  含终态或缺少 `run_id` 的旧式条目、或只跟踪当前运行的委托时，先前历史的对账成为 O(ledger) 的空操作。PR 正文报告：对带有 SQLite `delta` checkpoint 的 51 步
  `DeerFlowClient.stream` 轮次节省 186.7 ms (4.5%)，对隔离测量的中间件成本节省 46.1%。停止运行的对账、审批恢复、当前运行捕获与已压缩线程均不变。([#9304])

- **TUI：** 经管道输入的提示词保留其前导缩进。`_resolve_message` 此前对 `--print`、`--json` 与 `--cli` 的整条 stdin 消息调用 `strip()`，这会移除第
  一行的缩进却让后续各行保持缩进——通过管道传入类似 `printf '  - apple\n  - banana\n' | deerflow --print` 的 YAML 列表时，得到的提示词仍会解析成单个条目，因
  此这种损坏可能不被察觉。管道输入现在改经 `rstrip()` 处理，保留前导缩进与空行，同时仍丢弃尾部空白。仅含空白的输入仍以退出码 2 退出，显式的命令行消息仍优先于 stdin；`TUI.md` 已记载该行为。
  ([#9242])

- **前端：** 当知识库有很多文件时，知识范围对话框的操作保持可达。此前列表会长出对话框之外，因为内层 `ScrollArea` 从未成为受约束的元素，于是过长的文件列表盖住 Cancel 与 Apply 按钮，靠近
  末尾的条目无法被选中或应用。对话框现在限制在 `max-h-[calc(100dvh-2rem)]` 并配以 `overflow-hidden`，数据集列表自身滚动
  （`min-h-0 flex-1 overflow-y-auto overscroll-contain`），取代内层 `ScrollArea`；搜索框、已选计数与 Cancel、Apply 按钮保持固定，只有列表
  滚动。知识范围 E2E 测试断言最后一个文档能滚动进入视野，而 Apply 按钮不离开视口。([#9273])

- **上传：** 旧版二进制 `.doc` 与 `.ppt` 上传不再宣告无法发生的转换。这两个扩展名此前列在 `CONVERTIBLE_EXTENSIONS` 中，但锁定的 MarkItDown 0.1.5 对两者都
  会抛出 `UnsupportedFormatException`，因此上传成功却从未生成配套的 Markdown 文件。这两种格式已从转换集合中移除：上传仍会存储原始文件，但不会调用任何转换器，也不会宣告
  `markdown_file` 伴随文件，即使设置了 `uploads.auto_convert_documents: true`。`.docx`/`.pptx` 与所有其他转换不变，API schema 无变化；
  `FILE_UPLOAD.md`、`API.md`、后端 README 的上传表格、`upload_files` 的 docstring 以及模型可见的 lead 智能体提示词，现在都说明旧版格式只存储、不转换。
  ([#9286])

- **渠道：** 两个富文本边界情况不再在图片周围丢失内容。在飞书中，收尾代码围栏以 Windows CRLF 行尾结束的消息无法匹配围栏代码模式——该模式要求这一行在围栏之后立即结束——因此消息的其余部分留在未终止的
  代码块内，围栏之后的 URL 图片也从未被改写为飞书卡片可解析的链接；`_FENCED_CODE` 现在接受闭合围栏行结尾之前的可选 `\r`，使代码示例保持原样、围栏后的图片改写为链接，且不改变行尾。在钉钉中，富文
  本说明文字拼装会不区分类型地拼接每个片段的 `text` 值，因此携带 null 或数字 `text` 的内嵌图片会在附件被收集之前抛出 `TypeError`；
  `_extract_text_from_rich_text` 现在只按顺序拼接字符串片段，因此周围的说明文字得以保留，图片仍会被收集。([#9280])

- **控制台：** Token 用量的按天分桶遵循真实的日历时区，因此“Last 7 days”与“Last 30 days”在夏令时切换期间保持正确。此前仪表盘用一个应用于整个窗口的固定 UTC 偏移推导报告窗口和每
  一个天桶，因此处于 DST 切换另一侧、临近本地午夜的运行会移位或消失：11 月 6 日的纽约，7 天窗口从 10 月 31 日开始，却把 11 月的 UTC−05:00 偏移套用到仍处于 UTC−04:00 的午夜
  上，使当天 00:30 的一次运行被隐藏。仪表盘现在会随 `tz_offset_minutes` 一并发送来自 `Intl` 的浏览器 IANA 具名时区，并把两者都纳入查询缓存键；当 `Intl` 失败、不返回内容
  或提供数字偏移时省略该名称，且仅在具名时区请求返回 422 时用偏移重试一次。`GET /api/console/usage` 接受一个最多 128 字符的可选 IANA `timezone`，其优先于偏移：
  Gateway 会在第一个本地午夜以及每个运行或子智能体批次用量时间戳处解析该时区，显式给出无效时区返回 422。只用偏移的调用方行为不变，响应结构不变。([#9272])

- **MCP：** 返回 `structuredContent` 却伴随空白文本的 MCP 工具不再让模型拿到空工具结果。stdio 转换器把仅含空白的文本块当作已有内容，HTTP/SSE 拦截器只检查内容列表是否
  为空，因此有效载荷只存在于 `structuredContent` 中的成功结果会以空白文本到达模型，而 JSON 留在工件里。现在两条路径在决定是否需要 JSON 回退时都会忽略空白文本——包括远程
  transport 上的空白内嵌文本资源——并把 JSON 块前置于空白块之前，使空白无法把结构化数据挤出有预算的工具输出预览。非空白文本、媒体与错误结果保持既有路径；工具工件仍保留原始 JSON，
  `MCP_SERVER.md` 已记载更新后的行为。([#9088])

- **运行时：** 某次运行中发送的 Steer 更新不再泄漏到同一线程后续运行的记录历史中。`RunJournal` 此前只在每个新建日志实例内部按 `run_input_id` 去重 Steer 输入，因此下一次运
  行会再次看到上一次运行已写入 checkpoint 的 Steer 消息：它把这条过期指令记录为自己的 `llm.human.input` 消息之一并虚增其 `message_count`；而当后续运行复用了上一次运
  行 run 本地的 `run_input_id` 时，过期消息会抢先占据去重槽位，把后续运行实际的 Steer 更新从其日志中隐藏掉。`RunJournal.on_chat_model_start` 现在要求消息上标
  记的 `additional_kwargs["run_id"]` 与日志自身的 `run_id` 匹配之后才做 `run_input_id` 去重检查，因此每条 Steer 更新只在接收到它的那次运行中被记录一次。
  checkpoint 历史、模型可见的对话历史、普通的首条提示捕获、同运行重试与此前已存储的行均不变；`RUN_EVENT_STREAM.md` 与 `run_event_stream_contract.json`
  现在写明 `llm.human.input` 在接收到它的那次运行中把每条 Steer 更新计入一次。([#9260])

- **MCP：** `normalize_mcp_transport_alias` 现在会规范化 transport 拼写，因此配置为 `streamable_http`（也包括 `streamable-http` 或
  `streamablehttp`，大小写任意）的 MCP 服务器不再消失。此前运行时只路由精确字符串 `sse` 与 `http`；Gateway 会将 `type` 小写化而运行时不会，于是
  `build_server_params` 抛出 `unsupported transport type`，`build_servers_config` 丢弃该服务器，其工具被悄然移除。可识别的字面量会被去空格并小写
  化，streamable-HTTP 各别名映射为 `http`；未解析的 `$ENV_VAR` 占位符保持其精确拼写，因此往返仍可解析；未知类型仍被拒绝；`type` 优先于 `transport`，除非它为空或仅含
  空白（为空的 `type` 且无可用 `transport` 时解析为 `stdio`，因此 `uses_user_scoped_stdio_auth` 与实际建立的连接一致）。运行时的
  `McpServerConfig` 与 Gateway 的 `McpServerConfigResponse` 共享规范化后的值，已正常工作的配置保留其拼写与审批摘要。([#9090])

- **网关：** 当流清理与重试的首次读取竞争时，`POST /api/threads/{thread_id}/runs/wait` 不再挂起。同键重试可能找到已完成运行的流，随后却错过 END 标记，因为清理在存在性
  检查与首次读取之间删除了该流：内存桥会重建一个空流，Redis 路径则等待一个早已结束的生产者，因此尽管结果已保存，客户端仍然超时。缺失终态流的检查现在在负责订阅的任务中运行，使内存清理无法钻入检查与订阅之间；等待者
  会在每次心跳时复查，直到某个订阅交付数据；跨 worker 的等待则用心跳已有的按所有者范围的查找读取最新持久状态，因此当生产者租约恢复被禁用时，所有者结束后仍显示 `running` 的 `store_only`
  快照不再永远停滞。([#9216])

- **智能体：** 在 `use_responses_api=True` 与 `use_previous_response_id=True` 时，被裁剪的请求现在会重放保留的历史，而不是恢复裁剪前的 Responses
  链。裁剪可能让某条保留下来的 AI 消息仍携带响应 ID，于是适配器只发送最新问题加该 continuation ID——恰好恢复的正是预算护栏刚刚移除的那段历史——而溢出重试还可能重发与被拒请求相伴的同一个
  continuation ID。现在只要裁剪改变了请求，主动预算护栏与单次溢出重试都会清除外发消息副本上的 Responses continuation ID；未裁剪的请求仍经由前一个响应 ID 链接，原始存储的消息
  保留其 ID。([#9236])

- **子智能体：** 批次 worker 关停不再会在从未运行过的条目上烧掉一次尝试。此前 worker 可能认领某个条目并在派生的协程获得首次执行机会之前停止，因此条目的清理从未运行；在
  `max_attempts=1` 时，租约过期随后会让一个从未启动的条目失败。现在调度器会保留已认领的条目 ID 与租约所有者，直到协程真正启动；关停时通过既有的所有者检查交还未完成的认领：未启动的条目以尝试 0 回
  到 `queued`，另一个 worker 可以立即认领它且重试预算完好；正在运行的子智能体保留其尝试次数，较新所有者的租约不受影响。([#9245])

- **子智能体：** 持久批次条目遇到模型服务故障时会先等待再重试。等待时间从 30 秒开始逐次翻倍，上限为 30 分钟，连续故障时最多重试 12 次。
  只有在未执行任何工具时才会返还本次尝试次数。如果已执行工具，本次尝试仍计入 `max_attempts`，条目可能更早达到上限而失败。
  认领查询和所有权更新都会检查 `not_before`。HTTP 429 只会延迟受影响的条目，不会暂停整个批次。即使返还尝试次数，故障前消耗的 token
  仍计入用量。成功、普通失败、取消或手动重试都会清除 `not_before` 和连续故障计数。([#9022])

- **运行时：** 被取消的生产者租约释放不再使 Redis 的活跃生产者键滞留到 TTL 过期。如果 `finish_producer_lease()`、`cleanup()` 或 `close()` 在等待
  `_delete_if_token` 时被取消，`_stop_producer_lease()` 仍会设置 `lease.stopped = True`，于是之后的每次重试——包括来自
  `_watch_producer_owner` 的 `owner_done` 回调——都会撞上 `if lease.stopped: return` 守卫并跳过删除活跃键，使
  `producer_lease_state()` 卡在 `active`。现在停止过程会跟踪 `release_completed`，只在键删除完成或命中已被处理的 `RedisError` 或超时之后才把租约标记为
  已停止。`owner_done` 清理任务还会保留在 `_owner_cleanup_tasks` 中，并在 `close()` 里、自有 Redis 客户端关闭之前被排空，因此清理不再与客户端关闭竞争。
  ([#9084])

- **网关：** 排队消息不再会回答智能体稍后提出的澄清问题。此前智能体在处理一份报告时，一条排队的“把结果格式化为表格”可能被当作纯文本答案分派给智能体的追问“哪个季度？”，在用户回复之前就关闭了该问题。普通队列分派
  现在会在接纳后续消息之前（经由 `extract_unanswered_human_input_request`）以及获取运行槽位之后，检查线程中是否存在未回答的问题；如果问题待回答或无法读取 checkpoint，
  输入保持 `not_applied` 状态且其文本与文件完好无损，以便用户重试或移除。受管 worker 会保持排队消息为 `pending` 并暂停收件箱，直到问题被回答，包括 worker 在保存问题之后关停、或
  直接回复在到达图之前失败的情形；已保存的答案不会因后续失败而被重新打开。([#9135])

- **Helm：** 更改外部 PostgreSQL URL 现在会滚动更新 Gateway。此前 chart 只更新由 chart 管理的 Secret，而不更新 Gateway Pod 模板，因此运行中的 Pod
  保留旧的 `DATABASE_URL`，数据库切换可能让新旧 Pod 连接不同的数据库。在与集群连接的升级中，chart 会将 `postgresql.external.databaseUrl` 与已安装的
  Secret 比较，把 Helm release revision 作为 `deerflow.tech/postgres-revision` 注解同时标注到 Secret 与 Gateway Pod 模板上，并让
  Pod 指向由该公开 revision 派生的 Secret 键，使过期的缓存 Secret 无法满足替换后的 Pod；稳定的 `database-url` 键为兼容性保留。Argo CD 等离线渲染器可以设置非保密
  的 `postgresql.external.rolloutRevision`，且必须在每次 URL 或密码变更时递增它；自行提供 Secret 的运维者仍自行控制轮换。([#8999])

- **子智能体：** `tests_passed` 验收检查器不再把 pytest 参数 ID 误读为测试计数。在详细输出中，ID 为 `1 passed` 的跳过用例 (`test_parse[1 passed]
  SKIPPED`) 会让检查器看到通过计数，而名为 `1 failed` 的通过用例则相反。`_PYTEST_PARAMETER_ID_RE` 现在会在扫描计数之前，从详细进度行与简短报告行的
  `file.py::node[...]` 行中剥去方括号参数，同时保留用例结果、简短报告消息与运行器的实际总数，因此全跳过的运行仍验证为未验证，真实的失败仍然失败。([#9237])

- **子智能体：** `task` 子智能体的模型调用现在计入父运行的 `llm_call_count`。此前一个含一次 lead 调用与两次子智能体调用的父运行会记录全部 60 个 token，却只统计 lead 调
  用，从而抬高每次调用的平均 token 数。子智能体收集器发出的每条用量记录现在都带有 `count_call`，父运行日志在进度与最终交付之间对每个 `source_run_id` 只计一次。provider 报告
  时缺少用量元数据的调用会被排除在进度快照 (`snapshot_records(include_pending=False)`) 之外，直到任务结束，这样后续的报告仍可补充其 token；如果用量始终未到达，日志会统
  计该调用、为该模型标记 `usage_missing`、令运行成本保持未知，且任务与批次摘要会省略用量而不是显示零 token。provider 显式给出的零算作一次已知用量的调用。([#9235])

- **子智能体：** `SubagentBatchService` 关停时会阻拦任务派生，并能经受住重复取消。`run_once()` 曾可能在 `stop()` 取走快照之后仍派生 `_continue_batch`
  /`_execute_item` 任务，因为它在认领 await 前后从不复查停止标志；而 `_drain_stop()` 只排空最初那份快照，因此此后注册的任务或 execution id（例如 poller 正在
  排空时）从未被取消或等待。现在 `run_once()` 会在每次认领前后复查停止标志，其 done 回调会校验任务身份；`_drain_stop()` 循环排空直到不存在未取消的 execution 或
  continuation；`_execute_leased_item()` 在启动前的 `lease.renew()` 之后复查标志，使原生子智能体无法在关停期间启动；验收检查的 `finally` 排空会吸收重复取
  消，直到沙箱卸载完成，而不是让租约上下文停在排空中途。([#9166])

- **客户端：** SDK 的 `install_skill()` 成功后，缓存失败不再掩盖安装本身，也不会让对等进程停留在过期的技能目录上。此前归档写在提示词缓存失效之前，因此本地失效错误会作为安装失败传播，并引来对
  已安装技能的重试；而且由于没有发布共享重置，共享配置与技能文件的其他进程会继续提供其缓存的目录。现在安装把使安装用户的目录失效、重置本客户端的图、为该用户发布共享重置标记作为相互独立的步骤执行：缓存失败只记入日志，并
  返回成功的安装结果（归档错误仍会传播；被拒绝的重复安装不发布重置）。`publish_skills_cache_reset` 新增 `local_cache_invalidated` 参数，使本地失效失败的发布者也能
  在下次查找时应用自身的重置。([#9221])

- **调度器：** 单个损坏的定时发生项不再阻塞同一轮扫描中其余发生项的恢复。五个恢复扫描（`recover_expired_launch_claims`、`mark_stale_active_runs`、
  `reconcile_active_runs`、`cancel_stuck_once_tasks`、`reconcile_stuck_once_tasks`）此前在同一个会话中扫描全部候选并只提交一次，因此某一行的异
  常会回滚整轮扫描：启动时 `ScheduledTaskService.start()` 会将其重新抛出，Gateway 拒绝启动；轮询期间健康行被跳过，而损坏的 `launching` 行永远占据该任务唯一的活跃发生
  项槽位。现在每个候选都在自己的事务中提交，失败会被记录并只局限于该行（该行仍保留下一轮扫描的候选资格），与 `expire_queued_runs` 和 `reconcile_terminal_runs` 一致。存储
  的非对象 `metadata_json` 计为“无链接”，非对象的 `goal_verdict` 计为“无裁决”（路由到既有的 `unmet`/`no_verdict` 结果），而不是在 JSON 往返之后抛出异常。
  ([#9150])

- **技能创建器：** `init_skill` 现在会在生成的 `SKILL.md` 模板中给 YAML 的 `name` 值加引号。不加引号的类 YAML 名称（如 `on`、`2026` 或 `null`）
  此前会被 PyYAML 解析为布尔值、整数或 null，于是在作者填完描述后 `package_skill` 会拒绝生成的 manifest。新初始化的技能保持命令行提供的精确名称；可接受的名称、校验规则与既有
  manifest 均不变。([#9241])

- **智能体：** 一次性上下文超限重试现在在设置了模型 `max_tokens` 时、以及 token 估算值低于提示词真实规模时也会触发。两个缺口曾让线程在未声明 `context_window` 或
  profile 的第三方 OpenAI 兼容服务器（vLLM、DeepSeek、Qwen、Ollama）上卡在 400：`_declared_output_cap` 此前只读
  `request.model_settings` 与 `model.profile`，因此绑定在聊天模型上的来自 `config.yaml` 的 `max_tokens`（`max_tokens`、
  `max_completion_tokens`、`max_output_tokens`、`num_predict`）从未被预留；`overflow_target_tokens` 又把 provider 的真实
  token 上限与约 4 字符/token 的 `count_tokens_approximately` 比较，因此被拒绝的 CJK 提示词若估算值远低于上限，就完全得不出裁剪目标。
  `_declared_output_cap` 现在也会读取 `request.model` 上的这些构造期字段；新的 `parse_provider_usage` 从常见的拒绝措辞中提取提示与补全计数（“(P in
  the messages, C in the completion)”、较新 vLLM 的 “requested C output tokens and your prompt contains at least
  P input tokens”，以及 “your messages resulted in P tokens”）；重试会预留
  `max(output_reserve_tokens, reported_completion)`，并按报告的提示计数把允许的 provider token 预算换算成估算单位。当换算后的预算仍装得下被拒请求——或
  provider 只报告了下界——重试改为保留估算数量的 60%，而不是原样重发请求；布尔型输出上限会被跳过。([#9201])

- **标题：** 线程标题保持单行。`TitleMiddleware._fallback_title` 此前逐字复制第一条用户消息的前 50 个字符，因此在默认 `title.model_name: null` 时，
  多行的首条消息会把换行带进标题——把模型、线程与 token 字段挤出 TUI 的单行状态栏——而足够多的前导空白可能耗尽截取额度，只留下仅含省略号的标题。换行、制表符与连续空格现在会在字符截取之前折叠为单个空格；
  全空白的消息仍回退到 “New Conversation”；由配置的标题模型返回的标题按同样方式折叠；已存储的标题不会被改写。([#9046])

- **数据分析：** data-analysis 技能不再允许 Hive 风格的目录覆盖 CSV 自身的列。DuckDB 的 CSV 读取器把 `key=value` 形式的路径段当作分区，因此加载
  `year=2025/sales.csv` 返回的是目录的 `year` 值而不是文件中的值，之后从另一个目录重新打开同一文件时还可能复用错误的缓存行。
  `skills/public/data-analysis/scripts/analyze.py` 中的 `_load_csv` 现在用
  `read_csv_auto(?, hive_partitioning = false)` 读取其唯一显式指定的文件，而不是把它当作分区数据集。修复前写入的缓存会重建一次——CSV 缓存键已版本化
  （`literal-csv-path-v2`），因此升级后第一次查询会重新加载任何包含 CSV 的数据集，而不是复用可能带有目录推导值的行。([#9215], [#9513])

- **客户端：** 在长期存活的 `DeerFlowClient` 上安装技能，现在会在其下一个轮次可见。此前一次成功的 `install_skill` 不会改动客户端缓存的图与用户的技能目录，
  因此提示与延迟技能工具保留的是安装前的目录，而仅重置智能体仍可能在相同 app config 与用户下从缓存列表重建。归档安装成功后，`install_skill` 现在会为执行安装的用户调用
  `invalidate_user_skill_cache` 并重置客户端缓存的图，因此下一个轮次会用更新后的目录重建提示与延迟技能工具——在延迟模式下，图随后可以通过 `describe_skill`
  获取新技能的描述。失败的安装保持既有错误路径，其他客户端的图不会被刷新。([#9196])

- **智能体：** 分支出去的对话不再丢失父线程已查看过的图片。分支此前逐字继承父 checkpoint 的 `viewed_images`，保留父线程的 `actual_path`，因此在分支的下一个轮次，
  `ViewImageMiddleware._host_path_matches_request()` 会拒绝被继承的条目——它要求存储路径等于当前线程期望的宿主路径——并从模型请求中省略该图片，即使分支
  workspace 拥有完全相同的副本。该 middleware 现在在读取时通过 `_expected_host_path_for_request()` 与
  `_resolve_host_path_for_request()` 重新绑定：来自其他线程的继承 `actual_path` 只有在位于同一存储根、同一用户与同一虚拟路径之下且携带合法的 64 字符小写十六进制
  `sha256` 时才被接受，请求随后在验证其 `size` 与 `sha256` 之后只打开分支本地的副本。无摘要的旧版元数据、摘要不匹配（包括长度相同的文件）、缺失分支副本、跨用户路径、虚拟根不匹配、
  路径穿越片段与逃出挂载根的符号链接仍然被拒绝；重新绑定发生在 middleware 读取边界，不修改已持久化的 checkpoint。([#9167])

- **acp：** 内嵌的 `DeerFlowClient` 不再启动另一个客户端的 ACP 命令。`invoke_acp_agent` 的工具发现此前回退到进程中最后加载的 ACP 配置 (
  `get_acp_agents()`)，而系统提示却由客户端自身构造时的 `AppConfig` 构建，因此在编辑 `acp_agents` 之后创建客户端 B，会让客户端 A 在首次对话之前调用 B 的
  `command` 与环境。现在 `AppConfig.acp_agents` 是两者的唯一来源：客户端把自己的构造期配置传入 `get_available_tools`（从该配置选择的其他工具同样如此），
  `apply_prompt_template` 在构建 ACP 提示段之前从运行时配置解析缺失的 `app_config`，重复的解析辅助函数 `get_acp_agents` 与
  `load_acp_config_from_dict` 被移除。`reset_agent()` 以相同的客户端设置重建图；编辑过的 ACP 设置需要新的客户端。([#9208])

- **流式传输：** 内存中的流投递现在只复制 `StreamEvent` 的载荷，而不是整个事件对象。`MemoryStreamBridge.subscribe` 此前为每个订阅者深拷贝整个冻结事件，
  并对重连游标之后的每个重放事件再深拷贝一次；现在它以原始的 `id` 与 `event` 加上 `data` 的深拷贝重建每个投递的事件，因此订阅者修改嵌套的载荷数据仍无法影响其他订阅者或之后的重放，
  而心跳与结束标记保持其哨兵身份。在保留 100,000 条历史条目时，对最后 100 个小事件做 61 次重连重放的基准耗时从 1.39 ms 降到 0.59 ms；保留 1,000 条时从 1.09 ms 降到
  0.81 ms。([#9197])

- **运行时：** 线程 token 用量现在统计以 `interrupted`、`timeout` 结束或暂停在 `waiting_for_input` 的运行。`MemoryRunStore` 与 SQL
  `RunRepository` 中的 `aggregate_tokens_by_thread` 此前只聚合 `success` 与 `error` 运行（加上 `include_active` 时的
  `running`），尽管这些运行会通过 `update_run_completion` 持久化其消耗的 token 计数，因此 `GET /api/threads/{thread_id}/token-usage`
  低估真实用量，而当活跃轮次被停止或暂停时，线程的总量可能明显下降。`runtime/runs/store/base.py` 中的共享 `SETTLED_TOKEN_RUN_STATUSES` 元组——即
  `update_run_completion` 与 `seal_evidence` 接受的五个已结算状态——现在被两个存储以及 SQL 证据封存查询使用；`pending` 运行仍被排除，`running`
  进度快照仍要求 `include_active=True`。([#9023])

- **智能体：** 受保护消息恰好填满输入预算时，上下文预算裁剪器现在也会运行。`trim_messages_to_budget` 此前在 `protected_tokens >= target_tokens`
  时提前返回，因此在恰好相等时——系统提示加当前用户轮次与预算逐 token 相等——完整的超预算历史仍留在发出的请求上，而把预算提高 1 个 token 又会使其骤然缩小。
  该守卫现在只在受保护内容超出预算时才提前退出，因此在恰好放得下的边界上也会裁剪较旧的历史；原始消息与系统提示保持不动。([#9191])

- **E2B：** 已拥有存活或预热 e2b VM 的线程现在立即得到服务，而不是排在冷启动调用方之后。停驻在容量等待中的冷 `acquire` 会在整个等待期间占住其 acquire worker，
  因此当所有槽位被占满时（例如 `replicas: 2` 且默认 `overflow_policy: wait`），另一线程的 `acquire_async` 会一直阻塞到停驻调用方的
  `acquire_timeout` 到期，尽管复用并不占用容量。`acquire_async` 现在在一个独立于 acquire 池定容的专用复用执行器上探测线程的存活与预热缓存，线程没有可复用的 VM
  时回退到常规的按容量闸控的 acquire 路径。探测通过新的 `AcquireSerializer.try_hold` 以非阻塞方式取得按线程的串行器，键忙时报告不可复用，因为一次冷 acquire
  会在其整个容量等待期间持有该键，把复用调用方排在它后面会占满复用池。两条路径仍取得同一个按线程串行器，因此一个线程至多创建一个 VM；冷 acquire 保持其现有的池与 `acquire_timeout` 处理。
  ([#9175])

- **前端：** 重新打开其保存的 `tool_calls` 被持久化为 JSON 字符串的线程时，聊天历史渲染不再损坏。分组与结果匹配此前直接使用原始值，因此序列化后的列表会对字符串调用 `.some()`/
  `.map()` 并可能在 Steps 渲染之前崩溃，序列化的 `args` 对象则使工具步骤缺少其描述。现在由共享的仅展示用读取器——
  `frontend/src/core/messages/tool-calls.ts` 中的 `getToolCalls`——接受完整的 JSON 编码调用列表或普通 SDK 数组，也接受编码为 JSON 的参数对象。
  名称可读而参数无法解析的调用保留其结果并回退到空参数；无法解析的列表回退为纯助手文本。Steps 分组、结果配对、artifact 恢复与导出都经由同一读取器读取，从而对哪些调用属于一条消息保持一致；合法的 SDK
  数组原样通过，存储的消息与工具执行不受影响。([#9185])

- **TUI：** `--resume` 取空值或纯空白值时，现在会在会话开始之前在参数解析阶段失败并报用法错误（退出码 2，
  `--resume requires a non-blank thread id or title`）。此前空白引用被当作未提供，因此
  `deerflow --resume="" --print "continue"` 会静默启动一个新线程并以退出码 0 结束，不带此前的对话。非空白的 id
  与精确标题（包括任何前后空格）原样传入，不做改动。([#9195])

- **沙箱：** provisioner 的创建请求返回 2xx 且完整读取的响应体不可用时，现在会立即触发带所有权校验的回滚。
  响应码为 200 但响应体不是 JSON、不是对象、或缺少可用字符串 `sandbox_url` 时，此前会以普通的
  `RuntimeError`、`AttributeError` 或 `KeyError` 从 `_provisioner_create` 冒出，provider 的
  `except SandboxCreationError` 清理因此从不运行，可能已创建的 Pod 只能等待 provisioner 的 600 秒孤儿清扫；`sandbox_url` 为假值时则会在 60
  秒就绪等待中停滞，之后才回滚。现在响应在使用前先校验：不可用的响应体抛出携带 `SandboxInfo(sandbox_id, "")` 的 `SandboxCreationError`，内层
  `ValueError` 处理器在外层 `RequestException` 处理器之前接管 requests 的 `JSONDecodeError`。新的 `_is_usable_sandbox_url`
  校验器通过构建每个就绪客户端所构建的同一请求，拒绝坏 scheme、缺失主机、非法或零端口、空白或控制字符、非法 IPv4 字面量、IDNA 失败与不可用的主机标签，捕捉 `urlsplit` 接受但
  `requests` 或 `httpx` 拒绝的形式。最终状态非 2xx 时在解析响应体之前即以未确认为由拒绝，因为 `raise_for_status()` 接受 3xx，所以 302 不再会安排一次围栏内的
  DELETE。传输失败或响应体读取失败也不会触发立即回滚，仍由 provisioner 的幂等创建和孤儿清扫机制处理。
  诊断信息会报告状态码与沙箱名称，不回显响应体。([#9177])

- **沙箱：** 文档记载的 `sandbox.provisioner_url` 键现在是一个已声明的 `SandboxConfig` 字段，而不是未声明的 `extra="allow"` 附加项。拼写错误的键（如
  `provisioner_uri`）此前会被当作未使用的附加项接受，`provisioner_url` 保持为空，沙箱静默地以本地容器模式运行——在 Kubernetes 上，首次获取以低层 Docker 错误失败，
  而就绪检查仍报告就绪。声明该字段还会在配置加载时拒绝非字符串值（如 `false`、`0` 或 `123`）。当 `provisioner_api_key` 非空白而 `provisioner_url` 为空时，
  `AioSandboxProvider._create_backend` 会记录一条警告，点名两个键及补救办法：检查 `sandbox.provisioner_url` 的拼写并重启 Gateway（Docker
  Compose 上重新运行启动器），或者在本意就是本地模式时移除该 API key。该警告在惰性构建的 provider 首次构造时每个进程触发一次。([#9184])

- **智能体：** 显式激活的技能内容在隐藏的带来源标记的用户消息中，现在渲染在任务文本之前，而不是之后。当请求开头与此前某次请求一致时，模型 provider 会复用缓存的输入，
  而多变的任务文本此前位于可复用技能指令之前，因此激活同一技能的任务之间共享的缓存输入更少；受控 API 重放每次首次请求多获得约 512 个缓存输入 token，估算输入成本在 DeepSeek 上降低 16.9%、
  在 GLM 上降低 5.1%。技能正文与任务仍是同一条隐藏 human 消息中的转义文本——只有顺序变了。([#9181])

- **智能体：** 模型在首次工具调用之前先思考的轮次，在 Claude 上不再以 `Invalid 'signature' in 'thinking' block` 失败。
  `ToolErrorHandlingMiddleware` 此前只在 ToolMessage 被包装进其 JSON 信封之后，才把静态的 `_TOOL_RESULT_CONTRACT` 追加到系统消息——
  也就是从使用工具轮次的第二次模型调用开始——而 Anthropic 把 thinking 块签名绑定到系统提示，于是第 2 次调用拒绝了第 1 次调用的 thinking 块，运行以 “LLM request
  failed” 告终；同一处轮中变更还会让每次使用工具的运行都使 provider 前缀缓存失效。当请求绑定了工具时，该契约现在从第一次模型调用起就是系统提示的一部分，
  因此提示在一次运行的全部调用之间以及跨轮次保持一致；未绑定工具或未包装工具结果的请求原样返回，`deerflow_tool_result_contract` 标记仍会阻止模型重试时再次追加。
  工具结果之前的调用多携带约 100 个 token，作为交换，前缀缓存——包括 `ClaudeChatModel` 添加的标记——保持有效。([#9171])

- **微信：** 被平台拒绝的微信 (iLink) 发送不再被视为已送达。`/ilink/bot/sendmessage` 返回两个相互独立的状态码，而 `WechatChannel._ensure_success`
  此前只检查 `ret`，因此形如 `{"ret": 0, "errcode": 40001}` 的响应被算作已送达；`_send_with_retry` 只对抛出的异常重试，通道管理器又在发送成功后保留入站去重键，
  导致用户从未收到回复，也没有任何东西被重新投递。`_ensure_success` 现在套用通知路径的规则：省略状态码没问题，但只要给出 `errcode`（或 `ret`）就必须是数字零，
  于是非零或格式非法的状态码会抛出异常、`_send_with_retry` 会重试，去重键也不会被当作已确认。图片与文件附件发送走同一个辅助函数，适用同样的规则。([#9152])

- **沙箱：** `read_file` 现在可以在单独一行就超出输出预算时在该行内继续读取。当单行过长时，截断提示此前会让调用方转用 Bash，因此 Local 智能体可能只看到压缩(minified)过的
  JSON 记录或长日志条目的开头，而错过截断点之后的全部内容，包括其末尾字段。长行截断现在建议用 `start_line=N, end_line=N, start_column=C` 发起后续调用，其中 `C`
  是第一个未读的 Unicode 码点：列 1 保持普通的单行读取，更大的列返回剩余文本且不带来源行标签，每一页的文本与提示都保持在配置的预算之内。如果原始范围还包含更靠后的行，提示还会展示读完长行后如何按行续读；
  循环检测器把不同的列视为进展，同时保留其对同一位置重复读取的既有防护。([#9168])

- **沙箱：** 排在失败的沙箱获取之后的工具调用现在共享该容量失败，而不是各自发起自己的 provider 尝试。当同一用户与线程的同线程异步租约请求相互重叠、且进行中的 provider
  获取失败时，每个排队的调用方都会运行自己的获取并再次撞上同样的容量等待——
  包括容量服务不可用 (`capacity_backend`) 或仍在初始化 (`capacity_initializing`) 时的 E2B 结果。现在 `SandboxLeaseManager`
  按用户与线程对重叠的异步获取分组：带这些原因之一的 `SandboxCapacityExceededError` 会连同深拷贝的细节一起快照，并交给已加入该组的调用方，每个调用方抛出自己的副本，使回溯与诊断保持独立，
  而正在获取的调用方保留 provider 的原始异常。失败发布之后到达的请求会获得全新的尝试并可立即重试；关闭中、未知原因以及诊断无法复制的 provider 仍保持按请求各自处理的行为。
  `docs/guide/sandbox.md` 记录了该共享规则。([#9154])

- **飞书：** 入站飞书图片现在以与其字节相符的名称存储。飞书只把资源标注为 `image` 且不一定发送文件名，因此 `_receive_single_file` 此前把它存为
  `feishu_<key>.png`——或对 JPEG 字节保留诸如 `capture.png` 的发送名——而 `view_image` 随后把文件签名与扩展名比较并拒绝该文件 ("Image contents
  are image/jpeg, but file extension indicates image/png")，导致智能体无法读取刚收到的图片。现在图片以其字节声明的扩展名（JPEG、PNG、WebP 或 GIF）
  保存：缺失的扩展名会被补上，冲突的扩展名会被替换，已匹配的名字原样保留，无法识别的字节与非图片文件则保留飞书发来的名字。`view_image`
  所用的签名检查移入 `deerflow/utils/image_format.py` 的共享辅助函数，渠道与工具因此适用同一条规则；更正后的名字仍经过既有的 `normalize_filename`、
  唯一命名与禁止符号链接的写入路径，字节原样存储。([#9147])

- **沙箱：** 本地 AIO 沙箱创建不再因容器 CLI 卡死而无限等待。`_start_container` 此前通过 `subprocess.run` 运行
  `docker run --rm -d ...` 且不设超时，因此卡死的 Docker 或 Apple Container 守护进程会让 `create()` 无限期阻塞，同时占用端口预留、一个工作线程与一个跨进程
  `flock`——这是本地沙箱生命周期中最后一个无上界的等待。创建现在传入 `_START_TIMEOUT_SECONDS`（600 秒，刻意高于受限网络代理拉取的 300 秒预算，因为沙箱镜像更大）；
  卡死的 CLI 会抛出 `subprocess.TimeoutExpired` 而不是永久阻塞；端口预留保持原位，因为容器可能已被创建；异常在传播之前，其 `cmd` 与 `args` 会被改写为脱敏后的 argv，
  因此以 `-e KEY=VALUE` 形式发送的 `sandbox.environment` 值永远不会进入日志、持久化的运行错误或客户端。正常创建不变；首次冷拉取超过超时现在会失败而不是最终成功，
  因此预拉取镜像仍是推荐路径。([#8924])

- **前端：** 运行尾随 UI 不再被压在发送置顶垫片之下。`VirtualMessageList` 为把新发送的消息固定到视口顶部而渲染的视口大小的垫片，其后跟着
  `MessageList` 在它之后渲染的一切——"Working..." 的 `RunActivity` 指示器、`ToolApprovalCard`、审批加载与错误状态、尾随的计划任务事件行——
  因此活跃运行显示出一大段空白，在较长的线程上还会把指示器与可交互的审批卡片推到首屏之外。现在 `VirtualMessageList` 通过可选的 `onPinSpacerHeightChange`
  回调上报垫片高度（回调保存在 ref 中，因此回调标识的变化不会取消进行中的置顶链），且只在未提供回调时才回退到其内联垫片；`MessageList` 则把该高度并入该 UI 之后唯一的尾随底部内边距元素。
  `updatePinSpacer` 还会减去视口的顶部偏移，并从已渲染内容的包围盒测量尾随内容，从而避免垫片在内容溢出的列表上被撑大、在最初就能放进视口的短线程上偏小。([#8953])

- **建议：** 后续建议提示词不再嵌入无上界的消息文本。`_format_conversation` 此前包含客户端发送的每条消息的全文，而 web UI 发送最后六条，因此在一次研究回合之后，一份 50,000
  字符的报告会在每个回合都发给模型，只为产出三个简短问题——一个含两份此类报告的四条消息复现场景测得 100,133 字符的提示词，约 25k token。现在每条消息裁剪到前 1,000 字符，截断处以 ` …`
  标记；不超过 1,000 字符的消息不变；且只使用最近 20 条消息，因此总提示词也有上界（较旧的消息被丢弃，而不是被拒绝）。标题生成早已采用同样的裁剪方式。([#9016])

- **智能体：** 在 OpenAI Chat Completions 模型上，包含图片的 MCP 工具结果（例如浏览器截图）不再破坏线程。`ChatOpenAI` 把图片作为 `role: "tool"` 消息中的
  `image_url` 部分发送，而 Chat Completions 的工具消息只接受文本部分，因此请求被拒绝——而且由于该结果存放在 checkpoint 中，线程后续每一轮也都被拒绝。
  现在 `ModelContentCompatibilityMiddleware` 把图片块移出工具消息，放进紧随该轮工具结果之后的一条 user 消息，以中和后的工具名与调用 ID 标注为工具输出，
  并在工具消息中留下形如 `[Image 1: attached in the next user message]` 的编号引用。这一移动只适用于声明具备视觉能力的模型（`supports_vision`
  现在可为 `None` 表示能力未知，此时图片保持原位），且只在 langchain-openai 的 `_use_responses_api` 路由把调用送往 Chat Completions 时进行，
  因此发往 Responses 的请求仍把图片留在工具结果中。只有发出的请求改变：checkpoint 与 UI 保留原始工具消息，已含有图片结果的线程会在其下一轮恢复。([#8968])

- **模型：** Anthropic 配置现在经由 `deerflow.models.claude_provider:ClaudeChatModel` 路由，因此提示词缓存得以生效。setup
  向导预设、`config.example.yaml` 中的 Anthropic 示例与受管 Anthropic provider 此前都选择
  `langchain_anthropic:ChatAnthropic`，它从不添加 `cache_control` 块，因此每一轮都以完整输入价格、不缓存地重发完整的系统提示词与工具列表。
  标准 API key 的使用方式不变：`ClaudeChatModel` 保持非 OAuth 模式，以 `x-api-key` 发送密钥，并在系统提示词与工具上放置临时的 `cache_control` 标记。
  思考行为不变（Sonnet 5.5 不发送 `thinking` 块，Opus 保持 `budget_tokens: 4096`，受管目录模型保持 1024）；
  预设设置 `retry_max_attempts: 1`，使适配器重试不会与 SDK 的 `max_retries: 2` 相乘；
  显式写明 `use: langchain_anthropic:ChatAnthropic` 的配置仍与之前完全一样加载。([#8965])

- **工作区：** 运行结束时的工作区 diff 不再卡住 Gateway 事件循环。`record_workspace_changes` 此前在每次运行结束时内联运行 `compare_snapshots`；该
  diff 会从磁盘读取每个已修改文件的缓存基线文本，并对每个变更文件运行 `difflib.unified_diff`，因此一次波及 300 个 1000 行文件的格式化式编辑会让所有其他运行的流、
  请求与健康检查冻结约 1.7 秒（每隔一行都变更时为 6.5 秒）。现在比较经由 `asyncio.to_thread` 在工作线程中运行，事件及其载荷不变。
  由于 diff 工作线程读取的基线文本缓存会被记录过程的 `finally` 移除，被取消的记录会保护该 diff，等它完成之后再清理——这是快照文本扫描已经遵循的规则——
  等待期间的 diff 失败会被记录下来而不是丢失。缓存基线读取也不再触发严格的 blocking-IO 门槛。([#9159])

- **沙箱：** 技能匹配的子智能体在其运行从 checkpoint 恢复（例如 Gateway 重启之后）时，会保留主智能体的共享技能视图。该视图此前只存在于进程局部的运行上下文中，而从 checkpoint
  继续的运行 (`input=None`) 直接从待处理的工具节点开始、不重跑 `before_agent`，因此恢复后的 `task` 调用看不到视图，转而启动隔离沙箱而不是复用主智能体的线程沙箱。
  现在 `SandboxMiddleware` 还会在每条 `before_agent` 返回路径上把视图写入一个私有的、随 checkpoint 持久化的状态通道 `shared_thread_skill_view`
  ——运行没有视图时将其清空，因此受限子智能体无法继承上一个运行的视图——`resolve_shared_thread_skill_view()` 优先取活跃上下文，回退到 checkpoint 状态。
  由于技能名本身可能比其所描述的投影存续得更久，投影修订版会随技能名一起持久化，恢复的任务在复用沙箱之前通过既有的 pin 机制校验它，并在执行与清理期间保持 pin；修订版缺失或无法校验时以失败关闭方式退回隔离视图。
  该通道加入 `SERVER_OWNED_STATE_CHANNELS`，客户端无法伪造；它也会从公开状态与流响应中过滤掉。([#9020])

- **数据分析：** 导入非有效 UTF-8 的 CSV 现在会明确说明这一点，而不是以一条晦涩的 DuckDB 错误失败。DuckDB 只按 UTF-8 读取 CSV——读取 GBK 需要它的
  `encodings` 扩展，那会破坏该技能的离线 CSV 分析——因此中文 Windows 上 Excel 保存的 GBK 文件会让分析以
  `Failed to load CSV '<path>': Invalid Input Error: CSV Error on Line: 1` 终止，其中从未提到编码。在 DuckDB 拒绝加载之后，
  `analyze.py` 会以 64 KiB 分块、经 UTF-8 增量解码器重读该文件；当字节无法解码时，错误会指明编码，并请用户转换文件（例如在 Excel 中另存为 "CSV UTF-8"）后重新运行分析。
  通过解码字节而不是匹配 DuckDB 的消息，检查在不同 DuckDB 版本之间保持稳定；重读时的 `OSError` 会保留 DuckDB 的原始诊断；有效 UTF-8 但格式错误的 CSV 保持其原有错误不变。
  快速失败行为保持不变——不导出任何内容，也不发布缓存世代——`SKILL.md`、该技能的 `AGENTS.md` 与 `docs/guide/skills-and-tools.md` 记录了 UTF-8 要求。
  ([#9076])

- **数据分析：** data-analysis 的 CSV 与 Markdown 导出以及打印的查询表现在把嵌套值渲染为文本，而不是 Python repr。此前它们对每个值调用 `str()`，因此
  `list()`、`histogram()` 与 struct 结果会输出为 `[datetime.date(2024, 1, 2)]` 和 `Decimal('3.75')`，BLOB 输出为
  `b'ab'`，Markdown 与打印表格把 NULL 显示为 `None`。现在由 `_text_cell` 辅助函数为全部三种呈现面渲染每个值：嵌套的 LIST、
  STRUCT 与 MAP 值变为 JSON 文本——日期、时间与时间戳用惯用文本形式，DECIMAL 在能精确表示时作为数字，BLOB 用十六进制，非文本的 MAP 键（例如 `histogram()` 产生的日期）
  转为文本；顶层 BLOB 与 JSON 导出一样写成十六进制；NULL 在 Markdown 中是与 CSV 一致的空单元格（打印表格显示 `NULL`）；其他顶层值保持现有文本，因此普通列不变。([#9114])

- **沙箱：** 长的 `bash` 命令不再在沙箱审计期间卡住 Gateway 事件循环。`SandboxAuditMiddleware` 在事件循环上对每个 `bash` 工具调用分类
  (`awrap_tool_call` → `_pre_process` → `_classify_command`)，它始终位于主智能体与子智能体链中，最多 10,000
  字符的命令都会被接纳。五条高风险规则会从长串中的每个字符出发反复扫描到命令末尾：`base64\s+.*-d.*\|` 尝试每个 `base64`、其后每个 `-d` 以及再往后的每个位置（立方级，
  而且对无法再分割的命令它会运行三次——整条命令检查、子命令检查与 shlex 拼接检查）；三条 `>+\s*...` 重定向规则从一串中的每个 `>` 处重试；`rm` 规则围绕 `r` 重试其标志词的每种拆分。
  一条 10 KB 的 `base64 -d-d-d` 命令让事件循环卡了 6.8 秒，随后正常执行，因为其判定为 `pass`。现在重定向规则从一串中的第一个 `>` 开始 (`(?<!>)>+`)；`rm`
  规则用先行断言定位 `r` 并以占有量词取标志词 (`rm\s+-(?=\S*r)\S*+\s+…`)；`base64` 规则每行尝试一个候选，外加一个空白跨越换行符的 `base64`，
  并用原子组锁定该点之后的第一个 `-d` 与第一个 `|`。每条规则匹配的命令与之前完全一致，该命令造成的最长事件循环卡顿从 6,793 毫秒降至 5 毫秒。([#9157])

- **渠道：** `ChannelManager` 中的共享入站附件摄取 (`_ingest_inbound_files_impl`) 不再在 Gateway 事件循环上构造
  `httpx.AsyncClient`。同步构造客户端会经由 `ssl.create_default_context` 加载系统 CA 信任库，使循环在每条入站附件消息上都卡住——包括那些已在
  `INBOUND_FILE_CONTENT_KEY` 下携带内联字节（例如 Telegram 的附件）从而根本不使用 HTTP 客户端的附件。客户端现在惰性创建：当 `msg.files`
  中的每个条目都提供内联字节时，完全不构造客户端；遇到第一个由 reader 支撑的条目时，`_open_inbound_http_client()` 经由 `asyncio.to_thread`
  构造一个 `httpx.AsyncClient(timeout=httpx.Timeout(20.0))` 并在其余文件间复用。客户端设置失败（例如 `SSL_CERT_FILE` 损坏）只记录日志并跳过该附件，
  内联文件与消息文本仍继续处理；构造期间被取消时，会先将其排空，并经由 `await_drained` 关闭迟到的客户端，然后才传播 `CancelledError`。([#9123])

- **协调器：** 通过 `PUT /api/coordination/tasks/{task_id}/authorization` 轮换或重新授权一个受管的协调任务，不再杀死其存活的受委派
  worker。轮换会立即取代先前的 grant ID，因此绑定旧 grant 的存活 `runs` 句柄会以
  `AgentRunError(403, "Task authorization was revoked")` 失败，而
  `CoordinationWorkers` 在四个方面错误地处理了这种情况：`watch()` 在该任务已有 driver 时丢弃了新提供的 `(runs, grant_id)`；`authorize()`
  既不刷新活跃的 driver 与取消授权，也不设置 `_recovery_wakeup`（任务因此暂停至多 `RECOVERY_INTERVAL`）；`_drive()`
  中的 artifact 与结果捕获把 `403` 结算为永久的 `delivery_failed`，而该运行实际已经成功；driver 或后台取消在轮询中途遇到 `403` 时直接退出，
  不检查是否有更新的 grant。现在活跃授权记录在 `_driver_authorities` 与 `_cancellation_authorities` 中，由 `watch()`、`_cancel_job()`
  与 `authorize()` 刷新（后者还会立即唤醒恢复机制）；捕获像 `_admit()` 一样重新抛出 `403`；`_refresh_rotated_authority()` 让 `drive()`
  与 `_finish_cancellation()` 在 `403` 时切换到更新的 grant，同时在授权确实被撤销时仍然重新抛出，因此运行会暂停等待重新授权，而不是以投递失败告终。([#9120])

- **流式传输：** 重新连接到一个已完成但 Redis 流已被清理或过期的运行时，不再只报告一个单独的 `end`。持有有效 `Last-Event-ID` 的客户端在清理之后重新加入
  `GET .../runs/{run_id}/join` 或 `.../stream` 时会得到 `end`，以为自己已看过全部事件并跳过持久状态重载，从而静默丢失其游标与运行结束之间的事件；
  Web UI 通常通过其运行状态预检避开这一点，但直接的 SSE 与 SDK 客户端在每次此类重连时都会命中。原因在于 `sse_consumer`
  的 gap 分支仅通过 `isinstance(bridge, MemoryStreamBridge)` 在内存桥上识别重放游标。现在 `StreamBridge`
  提供非抽象的 `is_replay_cursor()`（默认 `False`），`RedisStreamBridge` 以 `subscribe()` 用于 gap 检测的同一规则实现它，
  `sse_consumer` 则询问桥而不是检查其类型，因此对已清理的终态流上的有效游标，两种桥都以相同的 `gap` 帧回应（`stream_replay_gap`，两个 ID 均为 `null`，
  `recovery: "reload_durable_state"`）。缺失或畸形的游标仍得到 `end`；保留窗口内的重连仍会重放；`"0"`/`"0-0"` 算作有效游标。([#9106])

- **钉钉：** 被钉钉拒绝的 markdown 回复现在会重试，而不是被当作已发送上报。钉钉拒绝机器人消息时仍返回 HTTP 200——应用层错误返回时不含 `processQueryKey`，P2P 的
  `batchSend` 会在 `invalidStaffIdList` / `flowControlledStaffIdList` 中列出被拒或被限流的接收者——但 markdown 回复路径此前只检查状态码，
  因此被拒的回复被记录后丢弃，用户得不到任何回答。`send_file` 已有的投递检查现在收进一个 `_robot_send_rejection` 辅助函数，它返回 200 响应意味着“未送达”的原因，
  由 `send_file`、`_send_p2p_message`、`_send_group_message` 以及支撑 `/connect`
  通知与 "Working on it..." 回复的两个 `sampleText` 发送方共享。markdown 发送方在被拒时抛出 `RuntimeError`，因此 `send()`
  走既有的重试策略（默认三次尝试）并在最后一次尝试后抛出；显式的 `null` 接收者列表现在正确地表示没有人被拒，而不是表示响应体畸形。([#9093])

- **记忆：** 从用户回合中剥离隐藏上传块不再耗时平方级。四处代码——DeerMem 的 `filter_messages_for_memory`、DeerMem 的
  `format_conversation_for_update`、该过滤器的 mem0 副本以及 Gateway 搜索投影 `visible_search_text`——此前使用惰性的
  `<tag>[\s\S]*?</tag>` 正则，对每个从未闭合的开始标签，它会一路扫描到文本末尾才放弃，因此 100 KB 的 `<current_uploads>` 每次剥离约需 2 秒。
  代价最高的是 DeerMem 的过滤器：DeerMem 默认开启记忆，其过滤在 `MemoryMiddleware.aafter_agent` 中同步运行于事件循环之上、遍历整个线程历史，因此这类消息一旦进入线程，
  其后的每个回合都会让 Gateway 事件循环卡顿数秒（实测最长卡顿 2,624 毫秒）。现在每次剥离先找到一个开始标签，再找其后第一个闭合标签，一旦缺少闭合即停止——更晚的开始标签也不可能闭合——
  DeerMem 的两处副本共享同一个 `remove_tag_blocks` 辅助函数，搜索投影则记住哪些标签名存在未闭合的开始标签。移除的文本与旧正则的输出完全一致，
  100 KB 场景从每回合 2.6 秒降至最长卡顿 20 毫秒。([#9109])

- **TUI：** `deerflow --resume "<title>"` 现在按最近活动而不是最近创建来查找线程。`Session.resolve_ref` 此前只搜索最近创建的 100
  个线程（`client.list_threads(limit=100)` 使用默认的 `sort_by="created_at"`），而 `--continue` 与
  `threads list` 按活动排序，因此创建得早但最近用过的线程落在标题窗口之外，恢复时报 "matches no existing thread"，尽管其完整 id 能通过 checkpointer 解析。
  有界的标题搜索现在传入 `sort_by="updated_at"`，通过 `DeerFlowClient.has_thread()` 的精确 id 检查仍然优先；驱动 `/resume`
  空参数选择器的 `Session.recent_threads()` 使用相同排序，选择器与标题查找因此保持一致。搜索仍以 100 个线程为界；重复标题现在解析到最近活跃的那一个。([#9103])

- **智能体：** 压缩被跳过或失败后，长线程不会再因此无法调用模型。每次模型请求前，
  `ContextBudgetMiddleware` 会把请求的近似 token 数与模型条目声明的 `context_window`
  （扣除为模型回复预留的空间）比较，只裁剪发给模型的请求副本。它会保留系统消息和当前
  用户轮次，保持工具调用与结果成对，先压缩较旧的工具输出，再移除最早的对话轮次，而
  checkpoint 与界面展示的历史保持不变。如果 provider 仍返回上下文超限的 400/413/422，
  `LLMErrorHandlingMiddleware` 会按 provider 给出的上限（没有数字时按被拒请求的保守比例）
  裁剪并重试一次。([#9099], [#9102])

- **数据分析：** data-analysis 的 JSON 导出现在在每一层嵌套深度都转换 DATE、TIME、TIMESTAMP 与 BLOB 值，而不只限于整单元格列。列表、struct 与 map
  内部的值此前会经过 `str()`，因此同一个结果中的时间戳可能在一列里是 `"2024-01-02T03:04:05"`、在列表里却是 `"2024-01-02 03:04:05"`，
  BLOB 可能在一列里是 `"6162"`、在列表里却是 `"b'ab'"`。作为日期、时间戳、decimal 或 blob 的 MAP 键会以其文本形式写入 (`{"2024-01-02": 1}`)，
  而不是让 `json.dumps` 因原始 `TypeError` 回溯而崩溃、产不出文件。MAP 键在任意深度具有 `UNION` 或 `TIMESTAMP_NS` 类型的列，
  会在打开输出文件之前以 `ValueError` 拒绝——DuckDB 客户端可能把两个条目合并为一个 `dict` 条目（例如同一个 `UNION` 中的 `DECIMAL(8,2)` `1.50`
  与 `DOUBLE` `1.5`）——错误消息会指明该列，并建议使用 `map_entries("<column>")` 或把键 `CAST` 为单一普通类型。
  会序列化成相同 JSON 文本的两个键仍作为第二道防线被拒绝；`DECIMAL` 处理、NaN/Infinity 拒绝以及 CSV 与 Markdown 导出均不变。
  同样的拒绝现在也覆盖 `TIMETZ` 键：Python 会把 `12:00+01` 和 `11:00+00` 这类值比较为相等，因此偏移不同但共享同一 UTC 时刻的时间会静默合并成一个条目。([#9098], [#9573])

- **记忆：** FTS5 事实替换失败不再把旧事实从智能体搜索中删除。DeerMem 检索适配器此前在插入后继索引行之前先删除旧索引行，因此插入失败时 SQLite
  连接中还挂着一次待处理的删除；下一次针对其他事实的成功写入会把两个操作一起提交，原事实便在一次无关更新之后从搜索结果中悄然消失。现在删除与插入在既有锁内的同一个连接上下文中运行，
  因此失败的替换会在下一个写入者使用该连接之前回滚，原始错误仍会到达调用方，成功的替换保持既有搜索行为。权威的 Markdown 事实存储是独立的，不受影响。([#9060])

- **调度器：** 存储时区不是字符串的计划任务——例如手动编辑数据库留下的 SQLite BLOB——不再逃脱调度器的按任务错误处理。`ZoneInfo(<non-string>)` 会抛出
  `TypeError`，而 `stored_next_run_at` 此前不容忍它（只捕获 `ValueError`、`OverflowError` 与
  `AttributeError`），因此该错误在启动后的簿记期间从 `_next_run_at_after_launch` 逃逸：任务保持 `enabled` 并停留在过期的 `next_run_at` 上，
  且从不记录 `last_error`。现在 `validate_timezone` 把 `TypeError`
  映射为与未知或畸形字符串时区相同的 `ValueError("Unknown timezone: ...")`，因此既有的不可调度任务路径会用 `last_error` 与 `next_run_at = None`
  暂停该任务，而被认领的轮询批次中其余任务仍照常启动并推进。([#9028])

- **运行时：** 在 `database.backend=memory` 下，每次运行创建、中断与回滚都会调用的
  `MemoryRunStore.create_thread_operation_atomic()` 不再扫描跨所有线程的全部内存运行。此前它每次调用最多读取两次
  `self._runs.values()`，分别用于幂等键重复检查、`reject` 的活跃运行检查与 `interrupt`/`rollback` 候选扫描，尽管 `_runs_by_thread`
  的存在正是为了避免这种全量扫描。新增的 `_runs_by_idempotency_key` 二级索引（每个键对应一组按插入顺序排列的 `run_id` 集合）在 `put()`、
  `create_thread_operation_atomic()`、`delete()` 与 `delete_by_thread()` 中与 `_runs` 同步维护，会释放空桶，并保留失败快照替换的原子性。
  重复键检查现在是 O(1)，按线程的扫描只触及 `_runs_by_thread[thread_id]`；确定性的 `_NoScanDict` 测试在旧的全量扫描下会失败。([#9077])

- **沙箱：** 远程沙箱上的 `str_replace` 不再把读取失败的错误消息写回为文件内容。若干远程 provider 把缺失或不可读的文件报告为 `Error: ...` 字符串而不是抛出异常，因此
  `str_replace` 会在该消息内替换 `old_str` 并写回：缺失的路径变成一个包含错误文本的新文件，不可读或非 UTF-8 的文件被该消息覆盖，且两种调用都返回 `OK`——先读后写门槛失败放行，
  因为以 `Error:` 开头的内容被视作无法审查的内容。失败的读取现在携带标记：`deerflow/sandbox/read_failure.py` 新增 `ReadFailureText`，由 AIO、E2B、
  boxd、OpenSandbox 与 Tenki provider 在 `read_file` 失败时返回，而 BoxLite 与本地 provider 改为抛出异常。
  `Sandbox.marks_read_failures` 声明该渠道（默认 `False`）；`sandbox/tools.py` 中的 `read_result_reports_failure()`
  是 `str_replace`、先读后写门槛与读取标记写入背后唯一的判定谓词，仅对未标记的远程结果回退到前缀检查，因此树外 provider 在采纳该标记之前仍保持保守的拒绝。在带标记的 provider 上，
  真正以 `Error:` 开头的内容就是内容——必须先读才能写；`read_file` 会把已标记的失败报告为错误结果而不是成功读取；验收检查与带编号的读取展示使用同一谓词。([#9074])

- **沙箱：** 含有一长串空行的聊天消息不再让整个 Gateway 进程卡顿数秒到数分钟。每次模型调用之前，`SandboxMiddleware.abefore_model` 都会在事件循环上运行
  `should_prewarm_sandbox`——无论 `sandbox.prewarm` 是否启用，因为配置门槛位于 `SandboxPrewarm.acquire()` 中更靠后的位置——而当它找不到信号时，
  会在该运行的每次模型调用时重新扫描。其中三个正则的耗时为平方级：`_COMMAND_RE` 与 `_TRACEBACK_RE` 在 `re.MULTILINE` 下以 `^\s*` 开头，而 `\s` 能匹配换行符，
  因此空行串内的每个行首都会扫过整段剩余空行并逐字符回溯；`_URL_RE` 则在一串始终到不了 `://` 的 scheme 字符中，从词边界之后的每个字母重新尝试扫描。由于 `re` 持有 GIL，
  20,000 个空行会让进程卡顿 4.1 秒，200,000 个则达 423 秒。现在 `_COMMAND_RE` 与 `_TRACEBACK_RE` 改为以 `^[^\S\n]*` 开头，由于 `^`
  本来就会在每个行首尝试，二者匹配的行不变；`_URL_RE` 改用原子组，每段 scheme 字符串只尝试第一个 scheme 起点，并把该起点之前的文本放回，因此 URL 移除行为不变。扫描是线性的——
  经过中间件处理 20,000 个空行只需 1.6 毫秒——结果完全相同，并由 `tests/test_sandbox_prewarm.py` 中的子进程截止时间测试固定。([#9095])

- **网关：** 每次就绪探针都会在构建 provisioner 探针的 HTTP 客户端时卡住 Gateway 事件循环。只要配置了
  `sandbox.provisioner_url`，`GET /health/ready` 就会在共享循环上调用 `_probe_provisioner()`，而
  `_make_provisioner_client()` 此前同步构造 `httpx.AsyncClient`——这会调用 `ssl.create_default_context()` 加载系统/certifi
  CA 证书库，即便对纯 `http://` 的控制平面 URL (`trust_env=False`) 也是如此；当 `trust_env=True` 且设置了 `HTTP_PROXY`/`HTTPS_PROXY`
  时，还会跨各个代理 transport 重复加载。现在 `_make_provisioner_client` 改为 `async`，
  并在构造 `httpx.AsyncClient(..., verify=verify)`
  之前通过 `await asyncio.to_thread(httpx.create_ssl_context, trust_env=trust_env)` 在循环之外加载 TLS 信任；
  `control_plane_trust_env()` 的语义不变；在设置中途超时或被取消的探针不会构造也不会泄漏客户端，并立即释放 `_probe_gate("provisioner")`。([#9083])

- **数据分析：** data-analysis 技能的 JSON 导出此前把 DuckDB 的 DECIMAL 结果写成字符串。`scripts/analyze.py` 向 `json.dumps` 传入
  `default=str`，而 `qty * 1.1`、`SUM(x) * 1.0`、`CAST(price AS DECIMAL(10,2))` 等常见表达式在 DuckDB 中返回的正是
  DECIMAL，因此同一类值可能在一列中输出为数字、在另一列中输出为字符串。现在 `_json_default` 序列化器在最短浮点文本能够往返还原原值时，把 DECIMAL 值——
  包括嵌套在列表与 struct 中的值——写成 JSON 数字；位于 BIGINT 边界的整值 DECIMAL 则写成 JSON 整数，与等价的 BIGINT 一致。
  double 无法精确容纳的值会在打开输出文件之前被拒绝：CLI 打印一条简短的 `Error: ...` 并以退出状态 1 退出，不触碰既有结果，并建议 `CAST` 为 `DOUBLE` 以接受舍入，
  或 `CAST` 为 `VARCHAR` 以保留每一位数字。其他类型保留 `str()` 回退；CSV 与 Markdown 导出不变；`skills/public/data-analysis/SKILL.md`
  与 `docs/guide/skills-and-tools.md` 记录了该行为。([#9087])

- **渠道：** 其余七个 IM 适配器——飞书、钉钉、Discord、微信、企业微信、QQ 与
  Buzz——此前仍在保存连接之前就消费绑定码，因此一次失败的写入会让用户留下一个不可用的码，浏览器仍在等待确认。它们现在调用共享的 `confirm_binding` 事务，由它一起提交绑定码消费、
  连接保存或所有权转移以及浏览器回执；回滚的写入会让既有绑定与未过期的码保持可用，而重投的事件会依据已提交的回执答复 "already processed"，不会恢复一条随后已被解绑或转移的连接。
  `confirm_binding` 新增可选的 `workspace_id`，使没有它的旧连接也能被确认；新增 `workspace_name_from_attempt` 解析器，
  在事务内部读取已锁定 attempt 的元数据（期间不得做任何 I/O）；并新增 `get_pending_binding_metadata` 读取，让适配器可以提前准备可选的查询——飞书就在写事务之外解析其群名称。
  ([#9085])

- **飞书：** 富文本 (`post`) 消息丢失其顶层标题。`backend/app/channels/feishu.py` 的
  `_parse_message_event` 此前只解析 `content` 段落数组，因此带标题的 post 到达智能体时没有标题，而只有
  标题、段落为空的 post 求值为空字符串并被当作空消息丢弃。解析现在读取 `content.get("title")`，当它是
  非空白字符串时把去除首尾空白后的标题作为第一段前置，与其余段落一样以 `\n\n` 连接；空白或非字符串
  标题被忽略，标题加附件的 post 保持其 `[file]` 占位符顺序。([#9041])

- **沙箱：** 模型传给 `grep` 的正则可能在几十个字符的一行上拖住整个 Gateway 进程。在默认
  `LocalSandboxProvider` 下，`find_grep_matches` 用 `re` 编译模式并无时限地在每一行上运行——唯一的守卫
  跳过超过 2,000 字符的行，这对指数回溯毫无作用；26 字符一行上的 `(a+)+$` 耗时 1.9 s，而普通的仅单词
  模式 `^(\w+\s?)+$` 在 51 字符的句子上超过五分钟。`re` 在整个匹配期间持有 GIL，因此即使搜索位于
  `asyncio.to_thread` 中，事件循环仍会停摆，进程中的每个请求都在等待。本地正则搜索现在用 `regex` 引擎
  匹配，它在匹配期间释放 GIL，并受所有行与文件共享的 `REGEX_SEARCH_BUDGET_SECONDS` (10 s) 整次搜索
  预算约束；预算耗尽时搜索以 `RegexSearchTimeoutError` 停止且不返回部分结果，`grep` 工具以建议
  `literal=true` 的错误应答。`re` 仍先校验模式，且编译前一个扫描器会转义 `re` 读作字面量的 `{` 与集合内
  的 `[`——包括 `(?#...)` 与 verbose `#` 注释内部——因此接受的模式及其匹配不变。字面搜索、长行守卫、
  大小限制、忽略规则与结果限制保持不变，在其容器内运行 `grep` 的远程 provider 不受影响。([#9034])

- **部署：** aio 模式下，当运维者的 `.env` 通过变量或尾随注释指向 rootless 或 Colima Docker socket 时，
  `make up` 会中止：`scripts/deploy.sh` 的 `read_dotenv_value` 此前 grep 该行并只去掉引号，因此
  `DEER_FLOW_DOCKER_SOCKET=${XDG_RUNTIME_DIR}/docker.sock # rootless Docker` 保持字面量，socket 预检
  报告 “Docker socket not found”，尽管 Compose 本会挂载解析后的路径。同一辅助函数还喂给收尾摘要，其中
  `PORT="3026" # public port` 会打印 `http://localhost:"3026" # public port`，写成 `${VAR}` 的
  `BIND_HOST` 则产生错误的 loopback/网络消息。`read_dotenv_value` 仍遵守 shell 优先级，并在文件从未
  提及该键时跳过探测，但除此之外经现有的 `compose_dotenv_path` 探测解析该键，由 Compose 完成解析——
  行内注释、引号与 `${VAR}` 插值；探测失败会在 `set -e` 下停止脚本而不是猜测，普通 `KEY=value` 行的
  解析与之前完全一致。`PORT` 与 `BIND_HOST` 在 `compose up` 运行之前解析，因此 dotenv 问题会在部署开始
  时失败，而不是在栈已启动之后；`DEER_FLOW_DOCKER_SOCKET` 只在挂载它的 aio 分支中探测。([#8964])

- **渠道：** Slack 与 Telegram 在保存连接之前就消费一次性绑定码，因此 `consume_oauth_state` 之后的数据库
  失败会烧掉该码并迫使用户从头再来，而重新投递的确认消息会得到无效码 (Telegram: invalid-link) 回复。
  两个适配器现在先校验平台身份，再调用仓库新的 `confirm_binding`，它在单个事务中提交码的消费、连接
  upsert——包括撤销先前所有者的活跃行并删除其凭证——以及浏览器回执。Slack 传入其渠道与消息时间戳，
  Telegram 传入其消息 id；与账号及工作区 id 一起哈希后构成存储在该尝试上的事件指纹。写入回滚时，先前
  绑定保持活跃，同一码在过期前继续可用；该窗口内同一消息的重新投递会读取已提交的回执，并以
  “already processed” (`BindingConfirmation.replayed`) 应答而不再次写入，且回复在提交后仍然送达。
  两个事务并发插入同一身份时，因唯一性冲突而插入失败的一方会回滚整个事务，包括绑定码的消费，再根据已提交的状态重试。([#9039])

- **MCP：** `MCPSessionPool` 中的三条路径可能丢失使分离的会话 owner 任务存活到其 `__aexit__` 结束的强
  引用，让事件循环的弱任务引用在 teardown 中途垃圾回收 owner，从而泄漏传输与子进程或丢失 teardown
  异常。`get_session()` 对属于另一事件循环的空闲受害者发出关闭信号时没有调用 `_track_detached_owner`，
  而一次逐出多个同循环受害者时，第一个 await 期间的取消会使其余受害者无人跟踪。ready-unwind 路径使用
  手写的 `close_evt.set()`、`task.cancel()` 与 `asyncio.shield(task)`，其 `except BaseException` 在没有
  `_track_owner_teardown` 的情况下吞掉第二次取消，于是 `_inflight.pop(key)` 释放了最后一个引用。而位于
  `close_scope`、`close_thread_scope`、`close_server` 与 `close_all` 之后的 `_close_owners()` 在关闭调用
  于 await 中途被取消时，让被中断的与剩余的已弹出 owner 无人跟踪。现在逐出在发出关闭信号之前跟踪跨
  循环受害者、在 unwind 时跟踪其余受害者，unwind 复用 `_shutdown(...)` 使被跟踪的 teardown 能在第二次
  取消中幸存，`_close_owners` 则把被中断的 (`targets[max(idx - 1, 0):]`) 与剩余目标交给
  `_track_detached_owner`。分离的 teardown 在 `_teardown_tasks` 中保持强引用，直到完成。([#9045])

- **技能：** #8907 之后，线程技能投影在长的 Windows 路径上仍然失败。在 `LongPathsEnabled = 0` 的原生
  Windows 上，`backend/packages/harness/deerflow/skills/projection.py` 的 `_projection_lock` 在普通路径
  上运行 `mkdir` 与 `open`，一旦锁目录超过 Windows 遗留的 248 字符 `CreateDirectory` 限制就抛出
  `FileNotFoundError: [WinError 3]`，其余检查使用的普通 `Path` 值要么以 `WinError 3`/`206` 失败，要么
  在长路径上静默报告 `False`。锁路径现在在 `mkdir`、`resolve` 与 `open` 之前先经过
  `extended_length_path(...)`，投影辅助函数——存在与新鲜度检查、pin 目录与固定、技能暂存、树摘要遍历、
  相对删除以及 mutation manifest 解链——也把路径经它处理，本地技能存储中的技能枚举与
  `parse_skill_file` 同样如此。即使长路径被禁用，长路径投影现在也能被创建、无需冗余重建即被识别为
  新鲜、被固定、被枚举并被清理。([#9048])

- **重放：** 重新生成带图片用户轮次的答案会丢弃内联图片，而通过 Edit & Rerun 提交说明文字可能把图片的
  data URL 推入 prompt 文本。Regenerate 此前把重放的人类消息重建为单一文本块，web 编辑器则预填内嵌
  附件的剪贴板 Markdown 表示。`_replay_source` 现在一起解析 checkpoint 内容与原始可编辑文本：它通过把
  当前与遗留的 `<current_uploads>` 上传前言与保存的 `ORIGINAL_USER_CONTENT_KEY` 标记匹配来识别它们
  （因此用户自写的相似文本能在重放中幸存），并在更旧的 checkpoint 把文档正文存在标记内时从原始块恢复
  可编辑说明。`_replay_content` 保留图片与文档块，经 `replace_content_blocks_text` 把变更的 prompt 放到
  第一个 prompt 文本位置，并让未变更编辑的块保持原样；`get_original_user_content_text` 与新的
  `prompt_block_text` 只拼接 prompt 块，把 text-plain 文档正文排除在附件块之外。模型请求就地框住每条
  说明，uploads 与 input-sanitization 中间件用 `get_original_user_content_text` 而不是
  `message_content_to_text` 保存原始文本，编辑器新的 `getMessageEditText` 编辑 Gateway 风格的 prompt
  文本，而 Copy 保留 Markdown 形式。([#9029])

- **计算机：** 在 teardown 期间取消 `ComputerSessionManager.start()` 的调用者可能使 backend 处于半关闭
  状态。在 `_finish_open` 中，失败或过期的 `backend.open()` 之后的清理路径直接 await 关闭任务而没有
  `asyncio.shield(...)`，因此取消 `start()` 会在 teardown 中途取消 `backend.close()`，并把任务留在
  `_cleanup_tasks` 中无人跟踪；而且由于 `_start_close_raw_task` 总是在 `key=None` 下注册关闭任务，撤销
  在途 open 的 `close(key)` / `close_thread(...)` 可能在 open 操作刚被标记完成时就返回，早于它派生的
  后续 `backend.close()` 完成。现在关闭任务在 `asyncio.shield` 下被 await，并按其会话 key 跟踪；
  `_await_shutdown` 共享单一截止时间，在自己的取消发生时取消其操作等待者，并经 `collect_more` 回调让
  `close`、`close_thread` 与 `close_all` 继续等待在它们等待在途 open 期间注册的关闭任务。opener 被取消
  时 backend teardown 现在会运行到完成，且后续关闭仍在运行时 shutdown 不报告成功。([#9033])

- **网关：** 当模型在改写中途达到长度上限时，`/api/input-polish` 会带着 `changed: true` 返回被截断的
  改写。该路由此前调用 `run_oneshot_llm`，它只返回文本并丢弃原始 `AIMessage`，因此长度上限终止元数据
  从未被检查。现在它改用 `run_oneshot_llm_detailed`，并用 `default_detectors()` 加
  `OllamaLengthDetector()` 检查消息——与其他地方相同的 provider 归一化信号：
  `finish_reason="length"`、`stop_reason="max_tokens"`、`finish_reason="MAX_TOKENS"`、Responses API 的
  `incomplete_details.reason="max_output_tokens"`，以及 Ollama 的 `done_reason="length"`。达到长度上限
  的响应以 HTTP 503 (`Failed to polish input`) 拒绝，而不是当作完整润色返回。
  每个长度检测器现在都在自己的异常守卫内运行：误读异常 `response_metadata` 形状的检测器会被记录并按不匹
  配处理，其余检测器继续检查，因此该路由保持统一的 HTTP 503 失败契约，而不是暴露一个裸 500；
  检测器元组在模块级别只构建一次，消息注解收紧为 `AIMessage`。([#8839], [#9445])

- **脚本：** 在 shell 导出限制性包镜像的主机上，`make config-upgrade`、`make dev` 与 config-version
  测试会在升级 `config.yaml` 之前失败。`scripts/config-upgrade.sh` 中的两个内联 Python 步骤此前用裸
  `uv run python` 运行，这会触发依赖解析并查询 `UV_DEFAULT_INDEX`、`UV_INDEX`、`UV_INDEX_URL` 与
  `UV_EXTRA_INDEX_URL`——对不承载的包应答 403 的镜像会中止升级。现在两个调用都传入 `--no-sync`，
  复用已安装的 backend 环境而不联系任何 index；当 backend 环境缺失时，独立升级仍会大声失败且 config
  不被改动。`scripts/serve.sh` 用 `uv run --no-sync python -c "import deerflow"` 探测已安装的
  harness：就绪时在 `detect_uv_extras.py` 之前升级，使 extras 检查检视升级后的 config；全新 checkout
  则把升级推迟到依赖同步之后；同步前的升级失败会在同步后重试，持续失败则以该退出码中止启动。([#9021])

- **控制台：** 控制台成本此前会丢弃以带日期快照模型 id 上报的用量。provider 在响应前先解析别名，因此
  `gpt-4o` 请求回来是 `gpt-4o-2024-08-06`，用量 journal 按该上报 id 归桶花费，而以配置别名为键的
  `_lookup_pricing` 找不到任何东西，使该桶在 `/api/console/runs` 总计与 `by_model` 行中无定价。
  `_lookup_pricing` 现在会剥离结尾的 `-YYYY-MM-DD` 或 `YYYYMMDD` 后缀，并在没有精确匹配时回退到别名
  的价格；精确匹配仍然优先，因此已单独定价的快照保留其价格。([#9015])

- **飞书：** 飞书富文本（post）消息中的 mention 现在能到达智能体。飞书把 post mention 作为携带
  `user_id` 与 `user_name`、没有 `text` 字段的 `at` 元素投递，但 post 解析器此前只读 `text`，因此每个
  mention 都被丢弃：“@_user_1 please ask @_user_2 to review” 到达时变成 “please ask to review”，
  只含 mention 的 post 被当作空消息忽略。`_post_mention_text` 把 `at` 元素渲染为与文本消息相同的
  `@_user_N` 占位符，优先用元素的 `text` 并回退到 `user_id`，因此开头的 mention 仍能干净剥离，仅含
  mention 的 post 不再被丢弃；以 post 发送的 `@bot /goal ...` 仍作为命令分发。([#8976])

- **技能：** SkillScan 的 `shell-destructive-command` 搜索在长的 flag 串上不再指数回溯。`rm` 模式此前
  允许 `--no-preserve-root` 匹配两个重叠分支，因此没有 root 目标的一串该 flag 会以 2^n 种方式尝试——
  384 字节中的 20 个 flag 耗时 5.5 s——而由于 `re` 持有 GIL，一次带内联技能文本的
  `review_skill_package` 调用会拖住整个 Gateway 进程；同一搜索在 flag 串与 `dd` 部分也存在平方与立方
  形态的开销。重写的 `_DESTRUCTIVE_RM_RE` 给每个部分一种匹配方式：`--no-preserve-root` 是普通 flag，
  递归 flag 之前的 flag 不含 `r`/`R`，递归 flag 在其第一个 `r`/`R` 处拆分，以词边界的 `rm` 结尾的 flag
  终止该串；新的 `_DESTRUCTIVE_DD_RE` 在下一个 `dd` 处停止。检测结论不变，除了 `rm -rf -rm /` 不再被
  标记，因为没有 `rm` 选项以 `rm` 结尾，这样的命令也不会运行。([#9032])

- **运行时：** 从内存存储中删除运行的 events 时，对不存在或唯一的运行不再扫描线程的整个历史。
  `delete_by_run` 此前无条件过滤并重建 event 与 message 列表，因此缺失的运行会在返回零之前遍历每个
  event，而删除线程的最后一个运行会重建空替换列表。按运行的 event 索引现在对缺失的运行立即返回，
  唯一运行的删除丢弃投影同时保留线程的序列水位，而仍有其他运行时，只有被删除运行包含 message 才重建
  message 投影；在 100,000 个 event 的线程上，缺失运行的删除从 6.81 ms 降到 0.0016 ms。([#9026])

- **线程：** 编辑消息并重跑现在会保留 `@` 选择的技能。编辑重跑此前只从源消息复制 `files` 与
  `referenced_message_contexts`，`skill_references` 被丢弃，重跑从未加载技能的 `SKILL.md`——编辑后的
  文本仍显示 `@skill-name`，这不是 `/skill` 命令，因此没有任何东西激活该技能。
  `_prepare_edit_regenerate_payload` 现在按 composer 选择器的边界规则保留其 `@label` 文本仍在编辑后
  文本中的每个选区：邮箱地址或 URL 中的 `@` 不是 mention，共享前缀的更长名称不计入，重叠的最长标签
  胜出，共享同一可见标签的选区仅在每个出现处都幸存时保留，从而被移除的成员永远不会被分发。
  `extension_mentions` 以同样方式保留，在编辑框中删除 `@name` 仍会丢弃该选区。([#8745])

- **子智能体：** 子智能体共享 lead 技能视图的持久化批次条目，不再在无法挂载独立技能视图的沙箱上失败。
  `task` 会传递 lead 的技能视图，但批次 worker 此前不传任何东西，因此在没有共享线程存储的 provider 上，
  带显式 `skills` 列表的条目得到自己的视图，并在第一次沙箱工具调用时以 “cannot share the thread
  workspace with a separate subagent skill view” 失败。`batch_task` 现在把 lead 的视图与投影修订记录在
  执行 spec 中作为 `parent_sandbox_skill_view`，启动前条目 worker 校验线程仍处于该修订并用
  `pin_thread_skill_view` 固定它，由心跳刷新，TTL 为两个租约周期。固定期间
  `ensure_thread_skill_projection` 不重建视图：同一 Agent 的运行保留固定视图，而会重建它的运行以
  `SkillViewPinnedError` 失败并指明批次，直到条目完成或批次被取消。只有 `OpenSandboxProvider` 通过
  `supports_skill_view_pinning` 选择加入；其他 provider 保持既有行为。([#8938])

- **LightRAG：** `knowledge_search` 现在围绕 query 摘取长 chunk 的片段，而不是保留其头部。该工具此前
  保留 `/query/data` 返回的每个 chunk 的前 `max_chars_per_chunk` 个字符（默认 800），但 LightRAG 默认
  1200 token 的 `CHUNK_SIZE` 约为英文 6000 字符或中文 1600 字符，因此 query 在更下方匹配到的内容即使
  LightRAG 把该 chunk 排在第一位也从未到达模型——在 32 篇文档的语料上，默认 mix 模式下 100 个答案只有
  46 个到达模型。`deerflow/community/lightrag/formatting.py` 中的 `query_excerpt` 现在返回覆盖最多去重
  query 词项的原样切片，当从行或句子边界开启仍能保留全部词项时取最短的这种片段，并在每个被省略一侧
  标记 `…`，这把该数字在各个模式下提升到 100 中的 94-96；没有匹配词项时原样保留旧的头部。图工具路径、
  旧文本路径与扩展的 `search_scoped` 都使用它，且 API key 在任何摘取或预算裁剪之前先被脱敏。([#8992])

- **子智能体：** 持久化子智能体批次在连续三次 provider 不可用的条目尝试后暂停，而不是把每个剩余条目的
  重试预算都耗在对已死端点的尝试上。当条目的结果携带框架所有的 `deerflow_error_fallback` 标记且
  `error_reason` 为 `transient`、`busy` 或 `circuit_open` 时，其失败计入连击；配额与突发限速失败不计入。
  仓库在批次执行 spec 中持久化连击与 `pause_reason`，在 owned-item 写入拿到锁之后刷新 SQLite 父行，
  使三个并发 finalize 无法各自记 1；并在成功、不同失败类别或显式 resume 时清除连击；暂停在在途条目
  完成期间保持，并跨重启存续。([#9002])

- **DeerMem：** DeerMem 整合不再持久化无效的事实时间戳，过期延展也改为以审查时钟为锚。
  `deermem/core/updater.py` 中的 `_parse_fact_datetime` 此前只给 naive datetime 附加 UTC 并保留非 UTC
  偏移，因此整合一条 `+08:00` 事实会写出 `2026-01-15T12:00:00+08:00Z` 这样被
  `datetime.fromisoformat()` 拒绝的时间戳，使整合后的事实对过期选择、逐出与时间衰减检索而言无法解析；
  解析现在用 `.astimezone(UTC)` 转换每个带时区的 datetime。`staleFactsToExtend` 此前仅由 `createdAt`
  计算 `days_since`，而 `_select_stale_candidates` 与 `_build_staleness_section` 以 `lastConfirmedAt`
  为锚，因此一条创建于 400 天前、最后确认于 100 天前的事实会得到 30 天延展，被写成额外的 430 个有效
  天数而不是 130 天，`lastConfirmedAt` 有效但 `createdAt` 损坏的事实则被静默跳过；延展现在使用
  `lastConfirmedAt` 并保留同样的 `createdAt` 回退。([#9009])

- **网关：** 即使第二个运行在同一线程上先于第一个响应构建完成，运行的 `/wait` 响应现在也返回该运行自身
  的最终状态。两个 wait 处理器此前都读取线程头 checkpoint，因此已完成运行的原始调用者收到的是更晚运行
  的答案。拥有该运行的 worker 现在在终态转换之前，把与其图调用匹配的根 checkpoint 记录在运行记录的
  `final_checkpoint_id` 中，并在自身 finalize 改变返回状态时刷新该选择；线程作用域与无状态 wait 处理器
  通过共享的 `read_wait_run_result` 辅助函数物化该 checkpoint，而不是线程头。缺失或被修剪的 checkpoint
  回退到运行的状态与错误；幂等重试的持久化状态响应不变。([#8996])

- **模型：** DeepSeek 系模型在 `finish_reason` 之前被切断的流不再执行被截断的工具调用。来自 #8934 的
  断流守卫——`OpenAIStreamTruncationMixin` 中的 `stream_truncated` 标记——此前只混入
  `GuardedChatOpenAI`，而 `GuardedChatDeepSeek`/`PatchedChatDeepSeek` 直接继承 `BaseChatOpenAI`，
  成为唯一没有该守卫的 OpenAI 兼容适配器；它们支撑 DeepSeek、Doubao、BytePlus、Kimi 与 GLM 预设。
  使用其中任何一个时，工具调用中途断开的连接会以 LangChain 静默补全的部分参数执行调用，因此
  `write_file` 可能把文件覆盖为部分内容。`GuardedChatDeepSeek` 现在按与 `GuardedChatOpenAI` 相同的
  顺序混入 `OpenAIStreamTruncationMixin`，被切断的调用因此携带 `ModelLengthFinishReasonMiddleware`
  用来丢弃它们的标记；完整的流行为不变。([#8993])

- **veFaaS 沙箱：** 上报 `Status: "Ready"` 的 BytePlus veFaaS 沙箱现在被视为运行中。
  `VeFaaSSandboxRecord.is_running` 此前只匹配 `"Running"`，因此存活的 `Ready` 实例会让
  `_wait_for_remote_running()` 超时，并被跨进程发现跳过。已终止的沙箱或快照现在抛出
  `VeFaaSSandboxNotFoundError` 或 `VeFaaSSnapshotNotFoundError`，而不是笼统的 `VeFaaSApiError`：
  控制平面以不带后缀的 `ResourceNotFound` 代码应答，新的 `_classify_api_error` 按错误消息与目标动作
  进行映射，同时对无关或函数级错误保持 fail-closed。可选的非空 `sandbox.vefaas.command`（也通过
  `VEFAAS_EXTRA_CONFIG_KEYS` 以扁平的 `sandbox.command` 接受）被转发为 `CreateSandbox` 的
  `InstanceImageInfo.Command`，因此以 `uid=1000` 运行 `/v1/shell/exec` 的非 root
  `all-in-one-sandbox` 镜像能在启动时准备好 `/mnt/user-data` 与 `/mnt/skills` 的属主，而不是在
  bootstrap、上传与技能同步时因权限不足而失败。([#8984])

- **前端：** 手动输入或粘贴的带方括号文本（如 `[topic]` 或 `[主题]`）不再阻止发送。composer 此前把任何
  匹配建议模板占位符模式的文本当作未填写字段而拒绝，因此只包含字面方括号 token 的请求（例如要求写一封
  带 `[主题]` 的邮件模板）无法发送。未完成字段现在是一种被跟踪的选区，只有当建议 prompt 或 Create 菜单
  模板插入它时才会创建：选择其一即选中其字段，未完成字段仍会阻止发送；字段在撤销、重做、粘贴、换行、
  内联引用编辑、拖动与草稿重载后存活；把整个字段替换为相同文本视为有意的字面量；输入润色仅在润色后
  草稿中的匹配无歧义时保留字段，否则保留原草稿。运行进行期间的后续发送同样适用该发送检查。([#8986])

- **智能体：** 推理中途的 `steer` 现在会在下游 `after_model` 守卫观察到被取消的工具调用之前重新规划。
  重新规划此前位于 `RunInputAdmissionMiddleware`，它处于 index 0，因此其 `before_model` 最先运行；
  而 LangChain 以相反顺序分发 `after_model` 钩子，所以它最后运行。`DurableContextMiddleware` 把
  未执行的 `task` 调用 checkpoint 为 `in_progress` 委派，用 “already delegated; do NOT delegate
  again” 永久毒化后续 prompt；`SubagentLimitMiddleware` 把这些幻影计入 `max_total`，在零个子智能体
  运行的情况下触发 `subagent_limit_capped`；`LoopDetectionMiddleware` 可能打上 `loop_capped` 并吞掉
  steer；`TokenUsageMiddleware` 则把用量错误归到被取消的回复上。重新规划钩子被拆分为
  `RunInputReplanMiddleware`，注册在 `SubagentLimitMiddleware` 之后、`TokenBudgetMiddleware` 之前，
  使计费 token 与 finish-reason 守卫仍然胜出，并且 `deerflow/extensions/ordering.py` 中的
  `OrderingConstraint` 声明固定了这一位置。([#8897])

- **计算机：** 在 `ComputerSessionManager.start()` 关闭被替换的 backend 时取消它，不再会放弃该关闭。
  被取消的同目标续期或端点替换此前会取消旧 backend 的关闭，而由于旧会话已离开注册表，稍后的
  `start()` 可能在旧 backend 仍在运行时打开同一目标，`close_all()` 也再无法触达它。现在两次旧
  backend 关闭都作为由管理器跟踪、不受调用者取消影响的清理任务运行，同目标续期在旧 backend 结束前
  保持标记为正在关闭，而关闭挂起期间对该目标的 `start()` 会等待，然后以 `CAPACITY_EXHAUSTED` 失败，
  而不是与仍在运行的 backend 重叠。([#8981])

- **智能体：** 当 durable-context 更新位于任务结果与下一次回复之间时，已完成子智能体的 token 用量
  再次计入 lead 运行。自 durable context 开始把变更持久化为隐藏消息以来，`task` 结束后的历史为
  `AIMessage(task call)` → `ToolMessage(task result)` → `HumanMessage(durable update)` →
  `AIMessage(reply)`，而 `_attribute_completed_subagent_usage` 从新回复向前回溯并期望紧邻其前的是
  工具批次——它在 durable 更新处停下，从未到达任务结果，因此花费 10,000 token 的子智能体对理应
  包含子智能体用量的 lead 预算毫无贡献，且 `TokenUsageMiddleware` 与
  `CompletedSubagentUsageMiddleware` 都存在此遗漏。回溯现在会先跨过 durable-context 更新再覆盖
  工具批次；真正的用户消息仍会终止回溯，因此由 `attribute_deferred_subagent_usage` 计费的被
  steer 的任务不会被重复计数。
  持久化的 todo 提醒与清除计划的通告现在以同样方式被跳过（`is_todo_reminder_message`），
  因此一个恰好在 Plan Mode 重新注入 todo 列表之前结束的 `task`——例如在压缩移除了原始 `write_todos` 调用
  之后——仍会把其子智能体用量计入 lead 预算；真实用户消息（包括 steer 回执），以及仅复用 `todo_reminder`
  名称、带 `hide_from_ui` 却无有效来源的调用方消息，仍会终止这次遍历。([#8978], [#9592])

- **网关：** 使用相同 key 的 `/runs/stream` 重试不再取消它所重试的运行。用更早请求的 `Idempotency-Key`
  重试 `POST /api/threads/{thread_id}/runs/stream` 会复用该运行，但在拥有该运行的 worker 上，重试收到
  的是创建者的缓存 `RunRecord`，因此 `stream_run` 把重试当作创建者，并向 `sse_consumer` 传入默认的
  `apply_on_disconnect=True`。于是在运行结束前关闭重试的流会应用 `on_disconnect`（默认 `cancel`），
  中断一个重试从未创建的运行——它由后台 `POST /runs` 或仍保持连接的 `/runs/stream` 请求启动。两条
  流式路由现在都像 `/runs/wait` 路由那样用 `start_run_reporting_reuse` 解析复用，并传入
  `RunStart.created` 作为 `apply_on_disconnect`，因此重试只观察运行，而创建请求保留其断开行为。
  线程作用域路由的缺失流 `gap` 帧现在由 `RunStart.reused` 决定，而不是共享的 `idempotency_reused`
  标志。([#8843])

- **TUI：** `/memory` 现在会显示已保存的 top-of-mind 摘要。在默认 DeerMem backend 下，内嵌客户端在
  `user.topOfMind.summary` 下返回 focus 摘要，但终端在文档根处查找它，因此在 focus 摘要保存之后运行
  `/memory` 的用户仍然看到 `top of mind: —`。该命令现在在事实计数旁显示已保存的摘要，并在 backend
  省略摘要或摘要为空时保留破折号。([#8970])

- **技能：** 原生 Windows 上的技能投影不再触发旧版 Win32 路径长度限制。`_replace_category` 把临时目录暂存在普通 category 父目录之下，
  向 category 根的调和以普通拼写遍历并替换条目，
  `_thread_view_signature` 把过长的 `entry.path` 值传给 `os.open`——任何一处都可能抛出 `WinError 206`，即使文件已经成功复制。暂存父目录、
  调和根与线程投影 category 根现在用既有的 `extended_length_path` 辅助函数转换，而 `SkillProjectionPaths` 保持普通拼写，因此沙箱挂载永远不会收到扩展命名空间。
  一个原生 Windows 回归测试以超过 300 字符的投影路径运行 `ensure_thread_skill_projection()`，并在既有的 `windows-latest` workflow 中执行。
  ([#8907])

- **模型：** 连接在 `finish_reason` 之前断开的流式工具调用不再被执行。当 OpenAI 兼容流在工具调用 chunk 之后结束时，SDK 会静默结束迭代，
  LangChain 补全部分的参数 JSON，留下一个合并的 `AIMessage`，其 `tool_calls` 与完整调用无法区分——在报告的复现中，`write_file` 以被截断的内容运行，
  把一个 169 字节的文件替换成 32 字节。`GuardedChatOpenAI` 现在监视其消费的流：如果工具调用 chunk 已到达但没有 chunk 携带 `finish_reason`，
  它会额外产出一个标记为 `response_metadata["stream_truncated"] = True` 的空 chunk。
  `ModelLengthFinishReasonMiddleware` 默认检测器中新增的 `StreamTruncatedToolCallDetector` 对带标记回复的处理与长度上限完全一致：工具调用被丢弃、
  附加通知，run 得到 `stop_reason=model_length_capped`。不带 finish reason 结束的纯文本流与完整的流不受影响。([#8934])

- **对话：** 编辑并重跑现在可用于失败的轮次以及未修改的提示词。prepare 端点此前要求源 run 为 `success`，
  因此在 provider 错误之后——或停止后只在 run journal 中留下可见的部分回复时——Web UI 自然的重试入口会返回 `409 Conflict` ("
  Only successful assistant runs can be edited and rerun")，提交未修改的提示词也会被拒绝，迫使用户为了重跑而改动一个字符。
  `POST /api/threads/{thread_id}/runs/edit-regenerate/prepare` 现在接受任何终态 run（`success`、`error`、`timeout`、
  `interrupted`），同时仍拒绝活跃 run；通过向后扫描已停止 run 自身的消息来解析仅存在于 journal 中的部分回复；并在每个查找阶段排除对历史隐藏的 run。未修改的非空提示词被接受，
  并保留用户选择的重试上下文（`skill_references`、`extension_mentions`、`knowledge_scope`、`files`）与 `latest_title`；
  重放请求省略过期的 `conversation_references` chip。只要草稿非空，内联编辑器即启用 Update and rerun。([#8950])

- **veFaaS 沙箱：** veFaaS 输出镜像现在拒绝在大小写或 Unicode 规范化下冲突的输出名。沙箱文件系统区分大小写，但做镜像的宿主机可能不区分，
  因此产生 `Report.txt` 与 `report.txt` 的运行——或同一名字的两种 Unicode 规范化形式——会让两个文件都出现在列表中，第二次下载静默覆盖第一次，
  使用户在幸存 artifact 下拿到错误的字节。OpenSandbox 镜像的 veFaaS 移植版带有路径限定这半部分，却丢掉了它的别名守卫。
  现在针对整个列表的 preflight 会把每个与不同拼写共享 NFC + casefold 名字键的远程路径标记为有歧义并带警告跳过——目录别名会拒绝其全部子项，
  超出文件与字节上限的名字仍会被检查——`_output_destination` 中的逐组件 `scandir` 检查会在暂存文件的键与宿主机上拼写不同的既有邻居相匹配时丢弃该文件，而不是覆盖其上。
  无歧义的名字仍与之前完全一致地镜像。([#8755])

- **setup：** 已发布的后端镜像现在可以安装远程沙箱 provider 的 extras。
  OpenSandbox SDK 是一个 `backend/pyproject.toml` 未重新导出的 harness extra，
  因此 `docker build --build-arg UV_EXTRAS=opensandbox` 会失败并报 "Extra `opensandbox` is not defined"，
  使用 `OpenSandboxProvider` 的部署不得不手工把 SDK 装进镜像的 venv。后端项目现在重新导出 `opensandbox`、`boxd` 与 `tenki` extras，
  `uv sync --locked` 能从 `uv.lock` 解析它们；release 与 nightly 后端镜像以 `UV_EXTRAS=postgres,opensandbox` 构建，
  Helm 部署无需自行构建镜像即可使用该 provider；BoxLite 因为会在宿主机上启动 micro-VM 而不包含在内。契约测试保证已发布构建的 extras 保持已定义并与 Helm README 一致；
  provider 文档与 `config.example.yaml` 说明了向 `UV_EXTRAS` 添加 extra 的方法——它会替换自动检测到的 extras，因此必须列出全部。([#8936])

- **能力中心：** 个人 MCP 插件表单中无法解析的 Server URL 现在会得到本地化提示，而不是浏览器自身的错误文本。能力中心的 Configure 表单此前把该字段直接传给 `new URL()`，
  因此 `foo` 或 `example.com/mcp` 这类值会抛出 `TypeError`，其引擎消息——`Failed to construct 'URL': Invalid URL`，
  无论语言区域为何都是英文——会落入表单的 alert，而只有能解析、但随后未通过 scheme 或凭据检查的值才会到达既有的 `invalidUrl` 文案。
  `capabilities/plugin-adapters.tsx` 中的 `ConfiguredPluginSettings` 现在经一个失败时返回 `null` 的 `parseUrl` 辅助函数解析，
  与错误 scheme 或内嵌凭据走相同的本地化路径。服务器侧拒绝不变：`POST /api/capabilities/installations` 返回的 422 仍显示其 `detail`。([#8811])

- **前端：** `truncateToCodePoints` 现在按码点而非 UTF-16 单元计算截断标记的占用。实现此前测量 `ellipsis.length`，
  因此 `🧪` 这类非 BMP 标记——一个码点占两个单元——会使正文比承诺的预算少保留一个码点，并可能丢掉码点预算本可完整容纳的标记。
  标记能否容纳的检查与正文切片现在都用 `Array.from(ellipsis).length` 测量标记。当前调用方只传入 `"..."` 或不传标记，因此其输出不变；
  `frontend/tests/unit/core/utils/text.test.ts` 中的回归测试固定了 astral 标记。([#8954])

- **模型：** GPT-6 采样参数剥离现在覆盖所有官方 OpenAI 路由，而不只是托管预设。当 `base_url` 被省略，或经尾随斜杠、
  `openai_api_base` 别名或 `OPENAI_API_BASE`/`OPENAI_BASE_URL` 指向 `https://api.openai.com/v1` 时，
  `config.yaml` 中路由到 `/v1/responses` 的 GPT-6 模型仍会发送 `temperature`、`top_p` 与 `top_logprobs`，
  而官方端点在 reasoning 激活时会以 HTTP 400 拒绝这些参数。旧检查把 `base_url` 与托管预设的端点做字面比较，因此只有托管 Settings 条目匹配。
  `deerflow.models.factory` 中新的端点解析（`_matches_official_openai_endpoint`）会在剥离之前规范化 scheme/host 大小写、
  默认 HTTPS 端口与尾随斜杠，并遵循 SDK 的 `base_url` > `openai_api_base` 优先级；自定义网关、Azure 部署、
  注入的 SDK 客户端与 `reasoning_effort="none"` 保留采样参数。([#8966])

- **技能创建器：** `aggregate_benchmark.py` 不再把没有测量到任何内容的基准运行报告为成功。路径打错或某个 eval 迭代什么都没写时，
  `load_run_results()` 会返回零个 run，
  而 `main()` 仍会写出全零的 `benchmark.json` 与 `benchmark.md` 并以 0 退出——随后
  `eval-viewer/generate_review.py --benchmark` 生成的报告会把它当作“已测量、无改进”来消费。该脚本现在以 1 退出并给出 stderr 诊断，不写任何文件，
  其诊断信息也走 stderr。它还接受 `SKILL.md` 与 `grader.md` 实际产出的扁平 `eval-<ID>/<config>/outputs/` 布局（把 config 目录视为一次 run）；
  空的 `runs/` 目录不再遮蔽同级的 `eval-*` 目录；delta 只比较在两种配置下都得到测量的 eval。([#8562])

- **智能体：** 持久化上下文不再在任一被跟踪字段变化时使提示词前缀缓存失效。
  `DurableContextMiddleware` 此前在每次模型调用时把 `<durable_context_data>` 块重新渲染进同一个请求槽位，因此摘要、委派账本、artifact 注册表、
  任务备注或目标的任何变化都会使相邻请求在 `messages[1]` 处分歧，
  而只有当新请求以完整先前请求开头时才复用缓存提示的 OpenAI 兼容端点随之停止命中前缀缓存（一次并行 `web_search` 批次后全前缀命中率从 68% 跌至 7%）。
  系统提示之后的块现在是一次性渲染进 `ThreadState.durable_context_snapshot` 的冻结快照，并以逐字节相同的方式重发；
  其后的每次变化都搭乘一条追加的隐藏 `<durable_context_update>` 消息，置于最新轮次之前并取代其重述的字段；累计 8 次更新（或 32 KB）后，尾部合并为一次完整刷新。
  摘要化会抢救最后一个完整块及其后的更新，因此被压缩的线程保有其摘要、账本与注册表。新线程上的第一个持久化字段会插入权威契约，并构成一次有意的缓存重置。([#7334])

- **钉钉：** 钉钉渠道不再在 HTTP 客户端设置上阻塞共享的 Gateway 事件循环。它的十个异步调用点（token 获取、stream ticket、附件下载、文本发送、AI Card 请求、媒体上传、
  `send_file`）此前内联构建 `httpx.AsyncClient`，
  在默认 `verify=True` 下该构造函数会经 `ssl.create_default_context` 同步加载 CA bundle，为这次磁盘读取卡住循环上的每个协程。
  新的 `_open_http_client` 辅助函数在构建客户端之前经 `asyncio.to_thread(httpx.create_ssl_context)` 加载 TLS 信任，
  因此在设置中途取消也不会泄漏未关闭的客户端。
  `_upload_media` 还传入显式的 `("upload", file_bytes, "application/octet-stream")` multipart 元组：
  裸的二元组会让 httpx 走 `mimetypes.guess_type`，其惰性的 `mimetypes.init()` 会在事件循环上 stat `mime.types` 文件。
  Blocking-I/O 锚点覆盖全部十个调用点。([#8898])

- **技能：** `data-analysis` 查询导出不再能覆盖其自身的输入 CSV。当 `--output-file` 解析到与某个输入相同的文件时——包括绝对、
  相对与父目录路径的不同拼写以及符号链接或硬链接——`analyze.py` 会把导出写覆盖到源文件之上并报告成功。现在 CLI 会在加载数据之前用 `os.path.samefile` 把输出路径与每个输入比较，
  并以 `--output-file must not overwrite an input file` 使参数解析失败，消息中给出两个路径。导出到单独的结果文件（包括覆盖上一次的结果）仍然可用；
  源文件保护规则记录在该技能的 `SKILL.md` 与 `AGENTS.md` 中。([#7715])

- **运行时：** 重连到一个已被清理的 memory 流现在会报告重放间隙而不是挂起。清理之后客户端携带有效的 `Last-Event-ID` 重连，
  会使 `MemoryStreamBridge.subscribe` 创建一个空流并等待永不到达的事件，客户端无从得知其保留的历史已不可恢复。当格式正确的重连游标指向缺失的流时，
  memory 桥会产出 `StreamGap`，其最早与最新事件 ID 均为 `null`，并保持流注册表不动，因此后续生产者仍可在同一 run ID 下打开新流。初始订阅、
  格式错误的游标与重连到被保留流的情形保持既有行为；间隙契约记录在 `backend/docs/STREAMING.md` 中。([#8925])

- **Artifact：** HTML 报告预览现在针对已保存的 artifact URL 解析 `<base href>`。预览以不透明数据文档的形式加载、没有 artifact URL，
  因此带有 `<base href="assets/">` 或空 base 的报告会在序列化的预览中保留该相对值，普通链接与浏览器加载的资源忽略报告所在目录；
  `http://[` 这类无效 base 会在预览准备期间抛出异常，而仅设置 target 的 base 会抑制注入的 artifact href。
  预览准备现在在序列化之前把报告的第一个 base href 针对其 artifact URL 解析（无效地址回退到该 URL）；仅设置 `target` 的 base 仍会获得 artifact 资源地址；
  空 base 保持为空，原生片段导航继续工作。内联替换的资源保持原始字节的完整性检查，浏览器加载的 script 与 stylesheet URL 保留其 `integrity` 属性；下载不变，
  行为记录在 `docs/guide/file-previews.md` 中。([#8935])

- **记忆：** `memory_search` 不再把损坏的检索索引报告为“没有匹配的记忆”。FTS5 索引是跨升级保留其文件的
  派生存储，被锁定、不可读或过期的索引会抛出 `OperationalError`，而搜索将其吞没为空列表；调用方无法区分
  索引中断与真实未命中。索引失败现在只记录一次并回退到规范化 Markdown 子串搜索，而偏离代码的 schema 会
  报告缺失的列，以便重建索引。畸形的 FTS5 查询语法仍降级为分词重试。([#8027])

- **子智能体：** 显式的批次条目重试以原子方式准入，两个并发的重试请求不再都能接受同一个失败条目。两个 SQLite 请求可能读到同一个失败的批次条目并通过失败状态检查；随后一个延迟的请求会重置一个更新的运行中、
  成功或新失败的尝试，丢弃其完成状态。重试端点现在把失败条目与其仓库读取时观察到的持久化重试代数放进一条条件 UPDATE 中匹配，该 UPDATE 同时推进代数并重置条目；
  观察到的代数已被取代的请求会收到 HTTP 409，更新的尝试、结果与继续执行的认领保持完好，即使两次失败共享相同的时间戳与尝试次数。
  迁移新增一个可空的 generation 列——既有条目在首次重试时得到 generation 1——而重试 POST 不携带客户端提供的 generation 或幂等键。([#7957])

- **任务接续：** 仅移除一张没有有意义说明文字的图片与一条空响应的压缩，不再驱逐更早的任务历史证据。启用任务接续时，这样的轮次会产生一个零来源的归档批次，它仍占用一个保留名额，挤掉一个此前可检索的来源。
  `task_continuity/archive.py` 中的记录提取现在跳过仅含空白字符的消息文本（有可见文本的来源保持其精确空白）；当被移除的消息没有产生归档记录时，捕获会原样返回既有任务历史，
  跳过归档写入与驱逐；带来源的捕获继续应用配置的每批次保留上限。([#8831])

- **沙箱：** 沙箱后端工具不再泄漏由直接图调用获取的 AIO 客户端。
  内嵌的 LangGraph agent 可以经 `config.configurable` 接收其线程 ID 并以 `runtime.context=None` 运行；
  这条路径上的工具会获取一个客户端并在图结束后把它留在活跃池中，而由于 checkpoint 只保存逻辑沙箱 ID，`after_agent` 清理可能释放另一个运行的替代客户端。当不存在可写的运行上下文时，
  每个沙箱后端工具现在对其实际使用的客户端持有租约，最后一个持有者在完成或出错时把实例归还预热池；重叠的工具获得不同的持有者，在 LangChain executor 中运行的同步工具跨取消保持其持有者，
  可写上下文（包括 `UserDict` 映射）在整个运行期间携带单一租约。急切获取会在联系 AIO 之前检查可写上下文，因此只读上下文采用延迟获取。([#8931])

- **渠道：** 个人 IM 连接在 Settings 中改为按账号管理，而不是按 provider 管理。已连接 Slack 工作区 A 的用户无法添加工作区 B：
  绑定对话框与连接轮询器把该 provider 的任何活跃连接都当作对新尝试的确认，而 **Disconnect** 调用的是部署级端点，因此普通用户解绑自己的账号会得到 403，
  管理员则可能停止机器人并撤销同事的绑定。现在每个绑定请求都会返回一个不透明、按所有者划定作用域的 `attempt_id`，全部九个渠道适配器都会将其透传给共享的连接写入，
  浏览器通过轮询 `GET /api/channels/{provider}/connect/{attempt_id}` 确认该尝试，复用既有的会过期状态与连接记录，无需 schema 迁移。
  Settings 为每个个人账号或工作区列出各自的 **Unlink my account** 操作并保持 **Add connection** 可用，而部署级禁用则成为单独的管理员操作，
  其确认说明会解释该操作将停止机器人并撤销所有账号；一次性码与 Telegram 深层链接不会进入轮询 URL 与缓存。([#8942])

- **技能：** 斜杠激活的技能会保留在其轮次的每一次模型调用中，而不只是第一次。激活提醒此前经每次调用的 `request.override` 到达运行；一旦激活副作用变为每次运行一次，
  工具循环的后续调用从状态重建请求时便不再携带它——因此 `/data-analysis ...` 只在通常仅用于挑选工具的那次调用中加载 `SKILL.md`。
  `SkillActivationMiddleware` 现在在该运行的每一次后续模型调用上、于斜杠消息之前的相同位置重放已记录的提醒，保持请求前缀稳定以利于提示缓存。
  每次运行一次的副作用仍只发生一次（一次 `SKILL.md` 读取、一次 `activate` 审计事件、一条使用记录、一次 secret-source 写入），
  后续响应不会再次收到 `skill_usage` 戳记，新的用户斜杠消息仍会全新激活。([#8612])

- **沙箱：** `write_file` 不再把先读后写门控自身的占位文本写进目标文件并回答 `OK`。
  门控把被拦截调用的 payload 省略为 `[payload elided: …; this write_file call was blocked …]`，模型把这段文字原样复制作为重试，
  而 `_reject_elision_placeholder_content` 只匹配工具输出占位文本（`[content elided: …]`），不匹配门控的渲染文本。守卫现在会拒绝任一模板的完整渲染；
  两者都位于 `deerflow.constants`（`READ_BEFORE_WRITE_ELISION_PLACEHOLDER_TEMPLATE` 与
  `WRITE_ELISION_PLACEHOLDER_TEMPLATE` 并列），因此被拒绝的措辞不会偏离渲染文本；拒绝信息会指明参数与恢复方式——先读取目标，再用真实内容重新发起调用。
  `str_replace` 对 `old_str` 与 `new_str` 增加了同样的检查：占位 `old_str` 会得到该原因，而不是误导性的 `String to replace not found`；
  占位 `new_str` 不再被逐字插入。出现在更大文档中作为引用内容的占位文本仍然被允许。([#8834])

- **智能体：** 成功而不返回内容的 MCP 工具不再破坏线程。结果存储为 `ToolMessage(content=[])`，
  Chat Completions 会将其序列化为 `"content": []`——OpenAI 要求至少有一个文本部分，因此请求被拒绝；又因为空结果保存在 checkpoint 中，之后的每一轮也都失败。
  `ModelContentCompatibilityMiddleware` 现在把空工具结果作为一个文本块发送：
  存在 `structured_content` artifact 时发送其 JSON（经 `neutralize_untrusted_tags` 处理），
  否则发送 `[The tool completed without returning any content.]`。只有模型请求发生变化——checkpoint 仍保留 `[]`，受影响的线程在下一轮即可恢复。
  HTTP 与 SSE MCP 服务器也获得 stdio JSON 回退：
  `_prepare_server_client` 与浏览器 OAuth 服务器中的最外层客户端拦截器会向具有 `structuredContent` 而无内容的成功结果添加文本块，
  因此 `ToolOutputBudgetMiddleware` 在每种传输上对仅结构化结果做一致的预算处理。([#8928])

- **前端：** `/api/memory` 代理现在与其他所有 Gateway 调用遵循同一个上游。
  它的两个 route handler 此前以 `http://127.0.0.1:8001` 兜底解析 `NEXT_PUBLIC_BACKEND_BASE_URL`，
  而 `/api/:path*` 重写与认证层使用仅服务器侧的 `DEER_FLOW_INTERNAL_GATEWAY_BASE_URL`；route handler 先于重写运行，
  因此只配置了内部变量的部署仍会把 `/api/memory*` 发往 `127.0.0.1:8001`——Docker 布局中前端容器自身的环回地址。
  这些 handler 现在优先采用 `DEER_FLOW_INTERNAL_GATEWAY_BASE_URL`，并为分离来源（split-origin）
  部署保留 `NEXT_PUBLIC_BACKEND_BASE_URL` 作兜底；把空值视为未设置（空值会在链中胜出，使每次 memory 请求的 `new URL()` 抛出异常）；并相对配置的基础目录解析请求路径，
  使挂在 `https://host/deerflow` 这类子路径下的 Gateway 保留其前缀。([#8729])

- **网站：** 在 TLS 终止反向代理之后的静态网站部署（`NEXT_PUBLIC_STATIC_WEBSITE_ONLY=true`）上，showcase 页面返回 HTTP 500：
  `createCompatibleClient` 连 mock 流量也路由到 `/mock/api/threads/*`，
  其 handler 从 `request.url` 取得 `/demo/threads/...` 并经网络获取，
  当代理向纯 HTTP 的 Next.js 服务器呈现 `https://` 时抛出 `ERR_SSL_WRONG_VERSION_NUMBER`。静态模式现在总是解析 `createStaticClient()`，
  因此 `/showcase/*` 直接读取 `/demo/threads/<id>/thread.json`（附带 no-op 的 `runs.cancel` stub），
  三个 `/mock/api/threads/*` route handler 则经 `static-demo-fs.ts`
  从磁盘读取演示 fixtures——包括 manifest 允许列表与 realpath 包含性检查，
  以及 `Range`/`If-Range`/`416`/`ETag` 流式语义——不再有服务器侧环回 `fetch`。落地页还在头部、首屏、各区块与页脚之间共享一个 `LANDING_CONTAINER` 网格，
  使它们的左缘在每个宽度下都对齐；把首屏 CTA 行与统计/合作徽章条保持为一行直至 768px；并在架构图中恢复 harness 层的 `02 ·` 前缀与不截断的插件副标题。([#8913])

- **Helm：** 离线 GitOps 渲染不再轮换内置 PostgreSQL 的密码。Secret 模板此前忽略 `postgresql.auth.password`，
  因此每次离线 `helm template` 渲染都会生成新的随机凭据，而把第二次渲染应用到已初始化的数据库时，Gateway 下一次启动会以 PostgreSQL 错误 28P01 失败。
  模板现在优先采用已安装 Secret 的 `postgres-password`，在连接集群的升级中即使配置值不同，也会把它同时复用于 Secret 与 Gateway DSN；没有已安装密码时（包括离线渲染）
  使用 `postgresql.auth.password`，该值为空则生成一个。字符串类型检查只在消费分支中运行，
  因此 `postgresql.auth.password=false` 对 `existingSecret` 与外部 DSN 部署仍是有效的占位值。
  chart README 的升级指南说明了在首次同步之前固定可用密码的做法，安装示例现在使用完整的镜像标签（`v2.2.0`；GHCR 不发布裸的 `2.2.0`）。([#8892])

- **知识：** 检索条目不再能在预算裁剪后失去其所引用的证据而存留。provider 可以用 `RetrievalHit.depends_on`
  （一组去重的、从 1 开始的更早命中位置）声明某个命中所需的证据，而 tool-output 预算此前独立裁剪各条目，
  因此被保留的条目可能丢失其 `Evidence: result [n]` 行背后的结果，或内联引用的摘录与来源记录。格式化
  器保留原始编号，在每命中预算内为证据行预留空间，并在依赖或可用正文放不下时整体省略该命中。后续预算现在
  以整条为单位投影条目，而不是按字节截断：只有当其引用的全部摘录与来源记录都能放进同一输出时，依赖型条目
  才保持可见；即使移除每个引用目标也放不下的条目会被先行排除；清理腾出空间时会重新考虑各条目。证据被省略
  的内联引用退化为纯标签；基于文件的预览为 `read_file` 提示预留空间，使重放时重新投影已存储的布局而不是
  重新裁剪；截断标记使用剩余空间；超大的依赖感知历史会在异步事件循环之外投影。其他结果保持既有的引用修剪。([#8631])

- **调度器：** 对计划任务的并发编辑不再能套用基于过期状态校验的调度。PATCH 或对话编辑此前
  读取任务、对照该快照校验新的频率、截止时间或运行上限，然后不经复查直接写入更新，因此
  调度、状态、下一次发生或限制的并发变更会在其间悄悄混入并被覆盖——并发编辑可能丢掉高频
  对话任务仍需要的 `max_runs` 上限。现在仓库会获取任务锁，并对照已校验快照重新比较
  `schedule_type`、`schedule_spec`、`timezone`、`status`、`next_run_at`、`end_at` 与
  `max_runs`，不一致则以新的 `409 task_changed` 错误拒绝该编辑（resume 也包括在内）；API
  指引是重新加载任务后重试。对每次运行新建线程的任务，仅改时间的编辑也不再清空其所选
  线程。([#8870])

- **调度器：** 过期的队列头不再阻塞其后继任务，启动也无法再与将其重新入队的认领恢复竞争。
  认领工作时，FIFO 复查此前仍会把队列超时已过的排队头视为活跃阻塞者，尽管批次选择已跳过
  它，因此一轮选出的后继在下一轮被拒绝；而由调度器轮询时间戳计算的启动租约，可能在缓慢
  轮询或锁等待期间、即在 Gateway 接纳运行之前就已耗尽，使恢复机制把仍在启动中的发生项重新
  入队。现在过期头会从认领时阻塞者中排除（任何运行中或启动中的发生项仍会阻塞其线程上所有
  等待的行），租约过期在认领更新内部按数据库墙上时钟计算，恢复机制在锁定发生项之后复查
  过期，Gateway 则在运行创建事务中校验发生项的租约与尝试代数，因此延迟的尝试会让位于当前
  认领，而不是在其之上启动。([#8849])

- **技能：** `music-generation` CLI 在请求曲目之前校验 `is_instrumental`。此前任何真值都会变成
  `True`，因此规格中携带字符串 `"false"` 会悄然订购一首纯器乐曲目并丢弃歌词。现在非布尔值会在
  提交之前抛出错误；缺少 `MINIMAX_API_KEY` 时会以退出状态 `1` 报告到 stderr，而不是作为成功
  字符串返回；SKILL.md 也注明带引号的值会被拒绝。([#8634])

- **协调器：** 任务 grant 的过期判定改用数据库时钟，而不是宿主机时钟。此前 dispatch 用 `time()` 铸造 grant
  的 24 小时 `expires_at`，且每次过期检查都将其与本地时钟比较，但协调任务由一个 Gateway 实例 dispatch，
  而任意实例都可能准入它的下一次运行或在重启后恢复它，因此时钟漂移会让落后的实例维持已过期的 grant，
  也会让超前的实例把存活任务对恢复机制隐藏起来。现在 grant 通过共享的
  `deerflow.persistence.clock.db_now` 辅助函数从数据库语句时钟铸造并与之比较，与 channel-lease 行为一致；
  grant 生命周期不变。([#8633])

- **MCP：** 持久化 MCP 任务控制租约现在以数据库时钟判定，而不是轮询者的主机时钟。租约过期
  判定与续租赋值此前都对照调用方提供的 `now` 来比较并写入 `lease_expires_at`，因此主机时钟
  超前的 worker 可能抢走活跃的认领，时钟落后的 worker 则可能在数据库租约已过期后仍续租或
  提交结果。PostgreSQL 的判定与过期赋值现在使用 `clock_timestamp()`，SQLite 在条件写入中
  使用其数据库时钟（取消认领在 `BEGIN IMMEDIATE` 之后读取）；PostgreSQL 的任务行会在判定
  之前以 `FOR UPDATE` 锁定，因此等待其他写入者不会让已过期的租约看起来仍然活跃。调用方
  提供的 `now` 仍作为到期时间与活动元数据的调度时间戳。([#8489])

- **setup：** setup 向导不再为 Anthropic 提供已停用的 `claude-sonnet-4-5` 预设，因此全新设置
  无法再配置提供方已不再服务的模型。剩余选项为 `claude-sonnet-5-5`（默认）与
  `claude-opus-4-5`。([#8884])

- **工作区：** 被重定向目标的符号链接不再从工作区变更 diff 中消失。符号链接快照从不填充
  `sha256`，因此比较会退回到大小与 mtime，只要二者碰巧一致，被重定向的链接——或普通文件与
  符号链接之间的互换——就会被报告为未变更。现在链接状态与目标会在大小/mtime 回退之前先做
  比较：符号链接的内容就是其目标，因此目标相同仍视为未变更；而当两个快照都没有记录目标时，
  元数据比较仍能检测出重建的链接。([#8630])

- **线程：** 附件目录现在能把仅大小写不同的线程 ID 彼此分开。用户作用域的线程数据此前位于
  `users/<owner>/threads/<thread_id>/`，在大小写不敏感的文件系统上，仅大小写不同的两个 ID 会解析到同一个
  目录，因此这些线程会共享并可能互相覆盖彼此的上传、工作区与输出。小写 ID 保持其目录名不变；包含大写字母
  的 ID 则映射为 `~` 加上其十六进制编码字节；客户端在请求与链接中继续使用原始 ID。使用持久化数据库时，
  Gateway 会在启动时把既有目录重命名为新写法，未匹配或有歧义的目录保留在
  `users/<owner>/threads/.attachment-recovery/` 下供人工恢复；已存储的宿主路径会在文件系统折叠大小写之前
  完成翻译，工具恢复（tool resume）时同样如此；provisioner 对 hostPath 与 PVC 子路径采用同样的命名。升级前
  请停止 Gateway worker 与沙箱，升级后重启沙箱以刷新其挂载；`database.backend: memory` 部署跳过此次升级，
  并使用 `directory_upgrade` 辅助函数离线迁移。([#8829])

- **Slack：** 被限流的 Slack 附件上传现在会重试，而不是直接放弃。`files_upload_v2` 直接用
  urllib 传输字节，因此 `429` 会以不带 `.response` 属性的裸 `HTTPError` 到达，而
  `chat.postMessage` 的重试循环检查的正是该属性，上传便在一次尝试后就放弃。现在附件上传
  最多尝试三次并遵循 `Retry-After`——最长 15 秒，更长的提示会停止投递该文件——且只重试
  确认的 `429`，因为 `completeUploadExternal` 的响应丢失可能发生在文件已共享之后。附件字节
  会在重试之前读取一次，因此沙箱在退避期间替换文件也无法改变上传的内容。([#8854])

- **Firecrawl：** Firecrawl 客户端现在在事件循环之外构造。`web_search` 与 `web_fetch` 此前在
  每次请求之前于调用者的事件循环上构造 `AsyncFirecrawlApp`，加载 TLS 信任库并使所有并发运行
  停滞；在构造中途取消则会泄漏已构造出的客户端。现在构造在屏蔽了取消的工作线程中运行；被
  取消的调用仍会关闭已完成的客户端，清理本身也能在反复取消中存活。([#8822])

- **技能：** `SKILL.md` frontmatter 中的重复键现在会被拒绝，而不是悄然解析为最后一个值。PyYAML
  的默认加载器会在审查时与运行时技能加载两处覆盖较早出现的键，因此携带两个 `description:` 键的
  技能能顺利通过校验，并以最后加载的那份运行。现在共享的 `load_skill_frontmatter` 加载器会抛出
  `found duplicate key ...`，在 YAML 合并键（`<<`）展平之前先校验映射，使合并来源也得到检查，
  并拒绝递归的合并引用；运行时解析器将该失败作为加载诊断呈现。([#8748])

- **MCP：** 成功的 MCP 工具结果会保留空的嵌入式二进制资源，而不是将其丢弃。此前转换只在
  错误结果中描述零字节负载，因此不带字节的非错误 blob 资源不会产生任何内容块，模型也就
  永远看不到结果的这一部分；现在它会变成一条 `Empty resource (<MIME type>)` 文本提示。当
  这类提示是唯一内容时，结构化 JSON 输出仍会与它们一起投影；非空资源保留其文件或图片块，
  服务端报告的错误也保留其既有的空负载处理。([#8739])

- **调度器：** 以仅含小时的 UTC 偏移（`2026-12-12T09:30:00+08`）存储的一次性任务，此前可能
  在网页任务摘要与编辑器中显示无效或错误的时间。前端会把携带偏移的时间戳原样传给浏览器的
  日期解析器，而要求显式偏移分钟的解析器会拒绝它们；逗号小数（`09:30,5`）、省略的秒、小写
  `t` 分隔符以及小时精度时间（`09+08`）都会落入同一缺口。现在解析器会把仅含小时的偏移展开
  为 `±HH:00`，用零分零秒补齐小时精度时间，并接受逗号小数，因此每种存储写法渲染出的时刻
  都与对应的 `±HH:00` 形式一致，且打开编辑器会保留原始存储写法。([#8659])

- **脚本：** `make dev` 与 `make start` 会相对 Gateway 实际运行的 `backend/` 解析显式的
  `DEER_FLOW_CONFIG_PATH`。启动器此前对照 checkout 根目录检查该选择器，因此
  `DEER_FLOW_CONFIG_PATH=custom.yaml` 这样的相对值在 Gateway 启动后指向
  `backend/custom.yaml`，却会在根目录处无法通过启动器的配置检查；现在显式选择器从
  `backend/` 解析，文件缺失时会直接拒绝并指明所检查的目录。用于 `uv` extras 检测而探测的
  Python 会在目录切换之前解析为绝对路径，因此 extras 检测在相对 `PATH` 条目下仍能工作，
  并与 Gateway 解析出相同的配置选择器。([#8813])

- **智能体：** Todo 完成提醒现在按内嵌线程与运行分别限定作用域。抑制键此前取自 `runtime.context` 中的线程
  与运行 ID，两者都带 `default` 回退，而内嵌图通过 `configurable.thread_id` 提供线程、runtime context 中
  既无线程也无运行，因此每个 SDK 运行都共享（`default`, `default`）这一个键，一个运行可能吞掉另一个线程
  的完成提醒。现在线程从 LangGraph 配置解析，运行从 `Runtime.execution_info` 解析；未设置运行 ID 的直接
  `create_agent` 图会把每次调用锚定到其 RunControl token（在 `after_agent` 中释放），独立的 `default`
  回退仍然适用。([#8802])

- **搜索：** 在 PostgreSQL 上，并发的工作区索引刷新不再发布重复的消息命中。共享同一个索引的
  独立 Gateway 进程此前先替换某线程的文档、之后再 upsert 其修订号，因此两次交错的刷新各自发布
  一份投影，搜索会不止一次地返回同一条消息。现在刷新在替换文档之前先用条件 upsert 认领修订行，
  因此并发的发布者会等待并可复用已提交的修订，陈旧条目的清理也由观测到的修订号守护。升级后，
  遗留的 PostgreSQL 修订会在每个用户首次消息搜索时重建；共享一个索引的 Gateway 必须在该变更
  期间一起停止并一起重启：混合版本可能使刷新死锁，并反复重建同一个索引。([#8790])

- **PPT 生成：** `ppt-generation` 合成脚本以非零退出状态报告失败。缺失的幻灯片图片此前以
  `Error: ...` 字符串返回，调用者可能将其误认为输出路径；其他所有合成失败都打印到 stdout 且
  进程以 `0` 退出，因此智能体可能展示一份从未写入的演示文稿。现在缺失的幻灯片会抛出
  `FileNotFoundError`，CLI 失败输出到 stderr 并以 `1` 退出——与图表及图片 CLI 一致——SKILL.md
  也记录了该契约。([#8761])

- **Helm：** Ingress 与安装后说明指向在 `nginx.service.port` 配置的端口。两者此前硬编码为
  `2026`，因此自定义端口会让 Ingress 路由到不存在的 Service 端口，说明也会打印错误的端口
  转发命令；现在 Ingress 指向 Service 的命名 `http` 端口，说明与 README 则从配置值推导
  端口。([#8763])

- **Helm：** `skills.configMap` chart 选项现在确实能投递技能。不带 `items` 的 ConfigMap 卷
  会把每个键平铺挂载到 `/app/skills`，而 ConfigMap 键不能包含 `/`，DeerFlow 又只从
  `public/<name>/SKILL.md` 这类目录加载技能，因此任何 ConfigMap 都无法提供技能。新的
  `skills.configMapItems` 列表（默认 `[]`）会作为 `items` 传给该卷，把每个键映射到一个路径；
  未设置时渲染出的卷保持不变。([#8777])

- **部署：** `make up` 会挂载所选环境文件定义的运行时路径。`docker-compose.yaml` 把
  `DEER_FLOW_HOME`、`DEER_FLOW_CONFIG_PATH` 与 `DEER_FLOW_EXTENSIONS_CONFIG_PATH` 插值进
  Gateway 的绑定挂载，且其头部说明这些可在 `.env` 中设置，但 `deploy.sh` 会为 shell 未设置
  的每个键导出一个 checkout 默认值，而 shell 变量优先级高于 `--env-file`：堆栈挂载的是
  checkout 的配置、扩展文件与 home，在那里生成密钥，并从示例种子配置检测沙箱模式，而直接
  `--env-file` 运行则使用操作者的路径。现在每个路径依次取：shell 值；否则为 Compose 从所选
  环境文件解析出的值（通过一次 JSON 桩渲染读取，因此 Compose 接受的每种 dotenv 形式都
  可用）；否则为默认值，并以绝对路径导出，相对路径以 checkout 为根。环境文件路径中的字面
  `$` 字符与转义都能在探测中存活，`make down` 也会解析相同的路径但不做准备工作。([#8807])

- **网关：** 客户端断开时，`/runs/wait` 现在会取消其运行。线程作用域与无状态的等待路由此前在
  每个桥事件之后轮询 `request.is_disconnected()`，但在 Gateway 的 `BaseHTTPMiddleware` 栈
  （`AuthMiddleware`、`CSRFMiddleware`）背后，这次窥探永远看不到 `http.disconnect`，因此
  `on_disconnect=cancel`（默认值）从不触发：被放弃的运行继续执行，线程保持忙碌，而同一线程上
  的重试在运行结束之前一直得到 `409`。现在 `wait_for_run_completion` 在一个任务中消费桥、在
  另一个任务中阻塞在请求的接收通道上，先完成者决定结果；只有创建该运行的请求才能取消它，
  `on_disconnect=continue` 仍让它继续运行，先到达 `END` 的运行绝不会被取消，而复用更早准入的
  重试绝不会中断原始运行。([#8792])

- **模型：** 原生 Gemini setup 预设已针对当前模型刷新。向导中的 Google Gemini provider 现在
  默认为 `gemini-3.8-flash`（此前为 `gemini-2.5-pro`，备选为 `gemini-2.0-flash`），并以标准的
  `api_key: $GEMINI_API_KEY` 字段生成档案，而不是旧式的 `gemini_api_key` 拼写；模型 ID 提示
  也接受任何其他 Gemini 模型。通过 `langchain_google_genai:ChatGoogleGenerativeAI` 发往
  Gemini 3.8 Flash 的请求不再携带该模型不支持的采样参数与候选数量，工具结果会回显 Gemini
  的 function-call ID，使每个结果都能绑定回请求它的那次调用；harness 现在要求
  `langchain-google-genai>=4.2.4`，即能在 LangChain 消息中保留 provider 调用 ID 的版本。
  ([#8787])

- **运行时：** 延迟的流清理不再淘汰在同一运行之下重建的流。`cleanup` 此前先睡过宽限延迟，然后
  淘汰注册表中该运行的任何内容，因此一个流在延迟期间被清理又重建的运行，其替换流会被过期的
  定时器抹掉——事件被清空、读取者被唤醒。现在清理会在等待之前先解析目标，并且只淘汰捕获的
  那一代，替换流及其重放保持完好。([#8784])

- **前端：** 在狭窄的 Artifact 面板中，过长的 Artifact 文件名不再挤掉预览控件。过长的文件名会
  溢出头部的单行——移动端面板为卡片只留约 280px——挤压来源/预览切换与操作按钮。头部现在把
  控件换行到文件名下方，草稿预览按需要的行数完整显示文件名，已保存文件选择器对过长名称换行
  以适配屏幕，悬停在收起的选择器上则会显示所选文件的完整名称。([#8793])

- **Docker：** `make docker-start` 现在会把根目录 `.env` 的 `PROVISIONER_API_KEY` 交给
  Compose。启动器此前在 `docker/` 下不带 `--env-file` 运行 Compose，因此 provisioner 与
  Gateway 的 `environment:` 条目只从 shell 插值该密钥，并用空字符串覆盖 `env_file` 从 `.env`
  加载的值；在 provisioner 模式下，除非该密钥碰巧已在 shell 中导出，否则 provisioner 会对每个
  `/api/*` 请求回答 401。现在启动器会把该密钥与其他透传密钥一起从 `.env` 导出，并按 Compose
  自身的方式解析每个值——包括引号、注释、`export` 行、美元符号与转义的空白——同时保持 shell
  中已导出的值优先；文档不再把该密钥描述为可选。([#8785])

- **子智能体：** 持久化的 `batch_task` 提交现在以发出它的模型消息为键。幂等键此前是 `run_id`（或线程 ID）
  加上 tool-call ID，因此在多个响应之间复用 tool-call ID 的 provider 会让真正的新 dispatch 与已存储的批次
  冲突并被悄然去重进其中，而同一调用的 checkpoint 重放也无法与不同的工作区分开。现在键是线程 ID、线程
  代次、来源 AI 消息 ID 与 tool-call ID 的 `batch-v1:` 摘要，且已存储的执行规格携带所请求工作的摘要。以
  相同请求重放同一调用会返回已存储的批次 ID 与状态，以不同工作重放则返回提交冲突；tool-call ID 与同一线程
  上更早批次匹配的调用同样报告冲突，因为旧版记录无法识别提交它的模型响应。新批次的回执把其条目计为
  pending，条目行会在读取计数之前刷入。([#8799])

- **运行时：** 流桥关闭期间，流操作会被栅栏拦住。在 `close()` 进行期间，排空进行到一半时到达的
  生产者或订阅者仍会被放行：`publish` 会重建刚刚被清理移除的流，因此关停期间写入的事件落入没有
  消费者会读取的流，而订阅也可能附着到正在被排空的流上。现在只要关闭仍在进行，内存与 Redis 两种
  桥上的 `publish`、`publish_end`、新建流与 `subscribe` 都会抛出
  `RuntimeError("Stream bridge is closing")`；重叠的关闭会保持栅栏直到最后一次排空结束，被取消
  的关闭会释放栅栏以便重试可以运行，而 `close()` 返回之后桥仍可复用。([#8379])

- **运行时：** 系统时钟回拨时，记忆流的事件 ID 仍保持有序。事件 ID 由壁钟时间戳与逐运行序列
  配对组成，因此同一运行两次发布之间发生的时钟回拨会压低时间戳分量，使重放游标比较的 ID 不再
  遵循发布顺序。现在每个运行的流会把时间戳钳制到其最近一次发布，因此 ID 在回拨期间持续递增，
  重放能在正确的事件处恢复。([#8771])

- **网关：** 项目回收站清扫不再删除由另一个 SQLite 数据库记录的存活文档。保留清扫的存储对账
  此前会遍历数据目录下的每个 `documents/` 树，并删除超过 24 小时未被引用的文件，因此共享该
  目录的一个全新或更旧的数据库——其行对所连接的数据库不可见——其已发布的原件与转换后的副本
  会被当作孤儿收走。对账现在只扫描所连接数据库已知的书架（shelf），包括恢复操作从已删除项目
  留下的书架；绝不在没有对应行时进入某个文档的 UUID 目录；即使项目已被删除也会收走被遗弃的
  `.staging` 上传；并跳过符号链接的树。恢复后合并清理失败时，会记录被丢弃副本的 `user_id` 与
  `stored_relpath` 以供手动移除，因为不再有清扫兜底来收走它。([#8801])

- **Artifact：** `view_image` 现在把缺失或不可读的图片报告为工具错误，因此 Artifact 注册表
  不再列出并不存在的图片。"Image file not found" 回复与图片元数据失败此前作为成功的工具结果
  发送，因此 Artifact 捕获会读取该诊断，并把该路径注册为一个能在检查点与压缩之后存活的可用
  Artifact。缺失的图片、在元数据查询与读取之间被移除的图片以及本地 stat 失败，现在都返回保留
  净化诊断文本的 `status="error"` 结果，并且图在压缩之前与之后都会跳过该图片。([#8796])

- **技能：** 安装带有损坏、加密或不受支持成员的 `.skill` 压缩包时，现在返回
  `400 File is not a valid ZIP archive` 而不是 `500`。压缩字节无法解码的成员（`zlib.error`、
  `LZMAError`、`ZstdError`）、加密条目、被截断的流，以及 `zipfile` 以 `NotImplementedError`
  拒绝的 ZIP 版本，此前都会逃过对话工作区与上传两个安装端点的头部级 `BadZipFile` 防线。现在
  解压会把它们归并为同一个 `ValueError`，并且 LZMA 与 zstd 改为惰性导入，因此未构建这些
  编解码器的宿主仍能加载 skills 路由，并使用其已有的编解码器安装压缩包。([#8758])

- **Artifact：** "Open in new window" 现在预览 HTML 与 SVG Artifact，而不是交回原始字节。
  独立查看器此前只识别代码与表格类语言，因此 HTML 或 SVG Artifact 会落到 Gateway 的直链（它
  按附件提供服务），新窗口动作变成了下载文件。查看器现在在沙箱化 frame 中渲染 HTML，并把 SVG
  渲染为由文件原始字节构建的图片，包括通过 BOM 检测的 UTF-16 解码；被截断的文件回退到包裹的
  文本摘录，面板内的 HTML 预览则改为从带不透明 origin 的 data-URL 文档渲染并遵循 Artifact 的
  doctype，而不是被强行置入标准模式的 blob URL。([#8798])

- **前端：** 侧聊的运行不再把 "New chat" 行写入缓存的线程列表。运行的 on-created 钩子此前会
  无条件写入该行，而列表只在拉取时才剔除侧聊，因此一次侧聊运行会在 @ 提及与对话引用选择器中
  留下一行未标记的条目，直到下一次列表拉取将其替换。侧聊面板现在会告诉 `useThreadStream` 其
  线程对线程列表隐藏，该流会跳过 run-created 写入。([#8766])

- **沙箱：** 本地 `read_file` 与 `download_file` 现在拒绝非普通文件，而不是挂起。它们此前用
  普通的 `open()` 打开解析后的路径，因此没有写入者的命名管道会让打开在内核中阻塞，并钉住受
  屏蔽的沙箱 worker 与该路径的读前写门槛锁。现在打开使用 `O_NONBLOCK`，并拒绝任何 `fstat` 未
  报告为普通文件的对象；带 `append: true` 的 `write_file` 仍可向命名管道追加。([#8779])

- **沙箱：** 在 E2B 上向包含非 UTF-8 字节的文件追加内容不再破坏该文件。E2B 没有追加写，因此
  适配器会先读取既有内容、拼接尾部再写回；此前的预读取按文本进行，其有损解码会在一次本应成功的
  追加中把每个无效字节改写为 U+FFFD。现在前像（pre-image）以字节形式读取和写入；预读取失败时
  的失败关闭行为与覆盖路径保持不变。([#8765])

- **部署：** `make prod-logs` 会以操作者选择的环境文件跟踪生产堆栈。生产日志命令此前总是
  追加 `--env-file ../.env`，因此以
  `DEER_FLOW_COMPOSE_ENV_FILE=/srv/deer-flow/stage.env make up` 启动的堆栈在被跟踪时，
  Compose 插值的却是 checkout 的 `.env`。现在 `docker.sh logs` 以 `deploy.sh` 相同的方式
  解析选择器——相对路径以 checkout 为根，仅在文件存在时传入——并拒绝不是可读常规文件的
  显式选择器；启动横幅的日志提示在选择器被提供时也会重复它。([#8752])

- **项目：** 保存过期的说明草稿不再覆盖另一个会话已晋升的记忆。项目页面此前在写入之前不做任何
  比较，因此编辑器持有草稿期间另一个标签页落下的记忆晋升或编辑，会在保存时被悄然替换。
  `PATCH /api/projects/{project_id}` 现在接受 `expected_instructions`；当说明随该字段一起提供
  时，仓库会锁定项目行（预先取得 SQLite 的写锁），并在与记忆晋升相同的锁下进行比较，不匹配时
  回答 `409 Project instructions changed. Review the saved instructions before saving your draft.`。
  编辑器保持分叉的草稿可编辑，并在其下方显示已保存的文本；在已保存版本被审阅之前，Save 保持
  禁用；如果无法加载它，"Reload saved instructions" 会重新获取，而不丢弃草稿。([#8731])

- **前端：** 所有重连尝试都失败之后才结束的运行现在会让聊天落定。前端为一个活跃运行允许三次
  重连；当全部失败时，没有流跟随该运行，也不会收到 `onFinish`，而将其标记为活跃的 runs 读取
  从不重新拉取，因此在服务器端运行结束之后，聊天永远加载不到最终答案，并且在运行输入可用时
  一直停留在 "Stop current task" 上，直到刷新页面或点击停止。当 runs 读取或缓存的输入读取报告
  一个没有流跟随的活跃运行时，聊天现在每 2 秒轮询该读取，并在运行离开活跃集合之后把线程刷新
  为已完成的运行；已确认的结束会被记住，因此滞后的读取无法重新加入该运行或让聊天重新变忙，
  重连预算保持不变，流式聊天也不会发送额外的 runs 读取。([#8746])

- **线程：** 重试线程创建现在会修复缺失的初始 checkpoint，而不是返回一个损坏的线程。`POST /api/threads`
  此前先写元数据行、再写空的根 checkpoint，因此 checkpoint 写入失败时返回 `500` 而线程已存在，幂等重试又
  在不检查 checkpoint 的情况下返回已存储的记录，使该线程的状态端点一直处于损坏状态。现在该路由在确认幂等
  创建之前会检查根 checkpoint，并在共享写入者预留下用已存储的元数据播种缺失的 checkpoint，在播种任务内部
  重新校验线程代次与持久租约；如果另一个 worker 已接管——可能在创建者察觉丢失之前就已发布进度——过期的
  创建者返回 `409`，且对方的 checkpoint 是历史中唯一的一个。种子发布与 checkpoint 删除在 checkpoint 连接上
  串行化，因此已完成的删除之后不会再出现旧的种子。([#8680])

- **沙箱：** 本地 `read_file` 现在与远程 provider 一样受 100 MB 下载上限约束。默认 provider
  此前不设大小上限地缓冲整个文件，因此模型创建的多 GB 文件可能在工具截断其输出之前耗尽
  Gateway。现在完整读取与区间读取都强制执行该上限（包括文件在读取途中增长的情况），并改为
  抛出 `OSError`（`EFBIG`），读前写门槛将其视为阻断，因此超限文件不会在未读取的情况下被替换；
  `bash`（`head`、`tail` 或 `sed -n`）可分段读取它。([#8772])

- **智能体：** 工具进度状态现在按内嵌线程隔离。`ToolProgressMiddleware` 此前把每线程的工具阶段与去重守卫
  状态键控在 `runtime.context.thread_id` 上，并带 `"default"` 回退，因此内嵌图——其线程由 LangGraph 的
  `configurable.thread_id` 携带、runtime context 中没有线程——全部共享同一个桶，让一个线程的守卫状态可能
  抑制或清除另一个线程的工具进度。现在中间件会先回退到图配置中的 `configurable.thread_id`，然后才是共享
  默认值。([#8770])

- **沙箱：** boxd 上的 `read_file` 对超过 100 MB 下载上限的文件会抛出 `OSError`（`EFBIG`），
  而不是返回错误字符串。该字符串曾让 `str_replace` 在 `old_str` 碰巧出现在错误消息中时替换其中
  的文本，并把结果写回覆盖原文件。现在错误抛出之后，`str_replace` 会在不触碰文件的情况下失败，
  读前写门槛也会阻止 `write_file` 覆盖它，并引导模型改用 bash（`head`、`tail` 或 `sed -n`）
  分段读取或修改该文件。([#8757])

- **前端：** 粘贴包含畸形条目的包裹式 `mcpServers` 定义时，现在会拒绝该定义并点名出问题的
  server，而不是把包裹误解析成一个 server。包裹式映射检查此前要求每个条目都是对象，因此一个
  类型写错的条目——或名为 `command`、`url` 或 `type` 的条目——会让解析器把整个包裹当作一个
  名为 `mcpServers` 的裸 server 读取，并丢弃已配置的其余兄弟条目。名为 `mcpServers` 的裸
  server 在能识别出传输方式时仍被接受：stdio 需要非空的 `command`，或受支持的远程传输
  （`http`、`sse`、`streamable_http`）搭配非空 URL。字符串取值的 `env` 与 `headers` 映射、
  `presentation` 元数据以及可识别的 `oauth` 设置不计为兄弟 server；空的 `type` 会回退到
  `transport`，再回退到 stdio，与 Gateway 一致。([#8692])

- **沙箱：** 用户上传的数据文件现在在所有远程沙箱 provider 上都可搜索，而不只是本地。用户数据
  豁免与显式 glob 优先级此前只在本地落地，因此在 AIO、E2B、BoxLite、Tenki、OpenSandbox 与
  Boxd 上，上传的 `app.log` 对 `ls`、`glob` 与 `grep` 不可见，即使使用显式的 `*.log` glob 也是
  如此——远程 `ls` 会在服务端修剪与解析器两处把它藏起来。用户数据根目录与数据命名 glob 现在
  在所有 provider 上都保留内容规则：远程列表只修剪仓库机制与在途上传；对默认镜像缺少 glob
  端点的 AIO，回退搜索会在沙箱内部运行 `find`，因此位于大型忽略树之后的匹配仍能返回。([#8720])

- **Provisioner：** Kubernetes 沙箱创建失败时不再拆毁另一个副本正在服务的 Pod。当两个 Gateway
  副本创建同一个沙箱 id 时，在 `409 AlreadyExists` Pod 竞争中落败的创建此前会在自己的
  Service 创建失败后执行无条件回滚，删掉获胜者的 Pod 及其支撑的沙箱。现在回滚只触及本请求
  创建的 Pod，且仅在确认 Service 缺失——即 `404`——之后执行；已存在或状态未知的 Service 会
  保留 Pod。每个接手了非自己所创建 Pod 的创建都会先记录携带该 Pod 不可变 UID 的
  `deer-flow/adopted` strategic merge patch，删除操作以 UID 与 resourceVersion 设防，而正在
  终止或在请求中途被替换的 Pod 会返回 `409` 而不是虚假的成功。没有 Service 的沙箱 Pod——
  Pod 写入已提交而其 Service 写入失败所致——会在启动时以及之后的创建中，经过十分钟宽限期后
  被清扫；chart RBAC 为 pods 增加了 `patch` 权限用于该接手标记。只有当每个副本都运行此版本
  时，这套协调才成立。([#8700])

- **Helm：** 卸载启用了 home 持久化的 release 时会保留工作区 PVC。支撑
  `/app/backend/.deer-flow`（SQLite 数据库、记忆、自定义智能体、每线程用户数据）的 PVC 此前
  没有保留策略，因此 `helm uninstall` 会将其连同工作区文件一起删除；现在 PVC 携带
  `helm.sh/resource-policy: keep`，由较旧 chart 安装的 release 需要先升级一次才能获得该策略。
  PostgreSQL 与 Redis StatefulSet 上由 Kubernetes 规定为不可变的 `volumeClaimTemplates` 标签，
  现在复用已安装模板的标签，其余则固定使用跨 chart 版本保持稳定的标签，因此升级不会再因被
  移除的 `helm.sh/chart` 标签而受阻。chart README 记录了卸载前的检查项以及重装时如何恢复
  工作区。([#8660])

- **前端：** 被拒绝的浏览器通知不再让刚结束的运行失败。在 Android 版 Chrome 上，`Notification`
  API 存在且权限可以被授予，但其构造函数会抛错，因为那里只有 service worker 才能创建通知；聊天
  页面在线程的 `onFinish` 监听器中显示通知，而 SDK 在其流的 `try` 内调用该监听器，因此这次抛错
  会把已完成的运行报告为流错误，把原始 `TypeError` 以错误 toast 的形式呈现，并跳过刷新线程列表
  的完成簿记。通知钩子现在会容纳构造函数失败，并且只在通知创建之后才开始其限流；
  `useThreadStream` 会容纳页面监听器的抛错，因此完成簿记总是会执行。([#8714])

- **技能：** 当某个输入无法导入时，data-analysis 技能会在导出之前停止。缺失的文件路径、不支持
  的扩展名，或 DuckDB 加载失败的 CSV，此前只会被记录并跳过，命令继续导出结果并发布一个悄然
  遗漏所请求输入的缓存生成。现在每种情况都会在任何导出或缓存发布之前以 `Error: ...` 与退出
  状态 `1` 中止；缓存命名空间随之改变，基于被跳过导入构建的生成会按需重建，而此前已发布的
  文件保持原位。([#8751])

- **Helm：** 内置 PostgreSQL 现在能在根目录归 root 所有的 PersistentVolume 上完成初始化。
  容器以 UID 999 运行，官方镜像的 entrypoint 在该模式下会跳过 chown，因此 `initdb` 会针对
  卷根目录运行，并在 postgres 用户无法写入的存储托管卷上失败，使数据库 Pod 反复崩溃重启。
  现在新数据库在卷根目录下的 `pgdata/` 子目录中初始化——`PGDATA` 会符号链接到它，因此通过
  `kubectl exec` 调用的工具看到的仍是同一个数据库——而卷根目录下已有的数据库按原样复用，
  不含数据库的非空卷则中止启动，而不是在其上初始化。该布局会针对官方 `postgres:16` 数字
  标签自动选择，包括 `<registry>/library/postgres` 镜像与按 digest 固定的引用；对其他兼容
  镜像，`postgresql.image.useChartDataDirectory` 可强制开启或关闭。([#8713])

- **部署：** 生产环境的 `make up` 横幅提示 `make prod-logs`，而不是 `make docker-logs`。此前
  的启动提示指向开发日志目标，它跟踪的是 dev Compose 项目，对命令刚启动的生产堆栈什么都
  不会显示。([#8736])

- **智能体：** 替换当前工作现在也会清空被弃置任务的 todos。以 `manage_current_work` 动作 `replace` 应答的
  steer 此前会停止旧的子智能体并清空被弃置的 Goal，却把旧的 todo 列表留在状态中，因此模型会继续看到它刚被
  要求弃置的工作的计划。现在 replace 步骤会清空 todos，而同一步骤中的 `write_todos` 调用无论工具先后顺序
  都会胜出，因此为替换工作保存的新计划得以留存，运行暂停期间保存的计划在恢复时也得到保留；两个工具都执行
  完毕后，增量客户端收到合并后的列表。([#8742])

- **技能创建器：** frontmatter 持有 PyYAML 无法构建的类日期 YAML 值（`2026-02-30`、
  `2026-11-26T25:00:00Z`）的 `SKILL.md`，现在报告 `Invalid YAML in frontmatter` 而不是带着
  堆栈跟踪崩溃。PyYAML 的时间戳构造器抛出的是 `ValueError` 或 `AttributeError` 而非
  `YAMLError`，而独立的 `quick_validate.py` 校验器与优化器的 `parse_skill_md` 此前都只捕获
  `YAMLError`；现在两者捕获与后端 frontmatter 辅助函数相同的异常元组，并保持各自既有的
  干净错误路径。([#8735])

- **沙箱：** AIO 上的 `str_replace` 不再改写文件的行尾。`read_file` 此前走 AIO 的
  `/v1/file/read` 路由，该路由把所有 CRLF 与裸 CR 都返回为 LF，因此在 CRLF 文件中改一个词会把
  所有行以 LF 写回，纯 CR 或混合行尾的文件也被同样改写；现在读取会通过下载路由获取存储的原始
  字节，区间读取则按与其他远程 provider 相同的规则切分行。超过 100 MB 下载上限的文件会抛出
  `OSError`（`EFBIG`）而不是错误字符串，读前写门槛把该错误视为阻断而不是放行——此前它会让
  `write_file` 替换一个从未被读取过的超大既有 AIO 文件。`str_replace` 匹配器还能处理跨越混合
  行尾的片段：匹配按文件顺序选取，`new_str` 中每个换行采用匹配文本中对应换行的行尾，编辑范围
  之外的行尾保持原样。([#8662])

- **前端：** 登录页面能在被继承的 `?error=` 代码下存活，并显示通用的失败信息。页面此前用普通
  索引在本地化错误表中查找代码，因此 `__proto__` 解析为 `Object.prototype`（React 拒绝渲染它），
  而 `constructor`、`valueOf` 或 `hasOwnProperty` 会把一个函数当作初始化器交给 `useState`；这些
  取值都会把页面替换成 Next 的错误屏，服务端渲染回答 `500`，而 `toString` 则显示
  "[object Undefined]"。现在只有错误表自身的键才对应一条消息；其他任何代码都像未知代码一贯的
  做法那样显示通用的 "Authentication failed."。([#8721])

- **线程：** 失败的分支不再留下没有属主记录覆盖的 checkpoint。分支操作此前在创建子线程的 thread_meta 行
  之前就写入其重放基点与头部 checkpoint，因此 checkpoint 写入失败、请求被取消、或另一个 worker 接管子线程，
  都可能留下没有属主行、可重放的 checkpoint，而清理无法移除它们。现在分支先预留子线程并持久化其元数据行，
  再复制重放基点与头部；每次写入（包括每个回滚步骤）之前都确认子线程准入；先移除子 checkpoint 再移除属主
  行，若移除 checkpoint 本身失败则保留该行。保留丢失时，已在进行中的写入会被排空并返回 `409`；插入确认
  丢失时，会与分支自身的元数据对账。([#8682])

- **前端：** 当 Gateway 运行在不同源上时，聊天请求现在会携带 Gateway 会话 cookie。LangGraph
  SDK 客户端的 `onRequest` 钩子此前只设置 CSRF 头，而 SDK 从不设置 fetch 凭据，因此浏览器使用
  其 `same-origin` 默认值：使用文档中的直连 Gateway URL 时，每个聊天请求都会丢下会话 cookie 并
  返回 `401`，而经 `fetcher.ts` 的 REST 调用保持正常。共享钩子现在为 `withGatewaySession`，
  它还会在每个请求上返回 `credentials: "include"`。([#8649])

- **前端：** 参数不是纯字符串的工具调用现在能正常渲染，而不是让聊天崩溃。工具 schema 可以让
  `description` 成为对象（例如富文本），而主智能体的消息组与子任务卡片头部此前会把这类参数直接
  传给 JSX；React 对对象子节点抛错，又没有错误边界，聊天页面就变成 Next 的错误屏，一条已存储
  的调用让线程在每次刷新时都坏掉。展示参数现在经过 `stringArg`（它只返回非空字符串），子任务
  收集器会先规范化缺失或为 null 的 args 容器，并保留每一步的本地化标签回退。`present_files`
  调用的 `filepaths` 中的非字符串条目不再抛错并隐藏有效文件；被后端拒绝的调用——例如路径在线程
  输出目录之外——在文件卡片与 Artifact 面板中不展示任何内容。([#8678])

- **模型：** Claude 模型的重试会遵循网关的小数 `Retry-After` 秒数与 `retry-after-ms` 提示。
  此前 `ClaudeChatModel._calc_backoff_ms` 用 `int()` 解析该头部，因此小数提示会抛错、落到
  HTTP 日期解析并被丢弃，而 `retry-after-ms` 拼写从未被读取；重试于是使用本地 2.4 秒退避，
  可能把整个预算耗尽在同一限流窗口内。头部解析现在位于共享的
  `utils.retry_after.retry_after_hint_ms` 辅助函数中——涵盖两种拼写、浮点秒数、毫秒单位、
  HTTP 日期回退以及 24 小时上限——Claude 与 Codex 两个 provider 都调用它，各自为 HTTP 日期
  提示维护自己的时钟。([#8656])

- **智能体：** 推理选择现在能在模型与对话切换后保留。主 Agent 此前在选定模型之前就解析继承的
  `thinking_enabled`，因此切换到档案要求思考的模型时，可能因 Agent 继承的关闭设置而拒绝运行；现在继承在
  模型选定之后应用，且只有显式关闭思考的请求才会送达采用 `on_disable_request: reject` 策略的模型并被其
  拒绝。在网页 UI 中，某个对话里选定的推理努力会被悄然重置，因为已保存的覆盖值只有在与共享的当前努力一致
  时才算有效，于是在另一个对话里修改努力会丢弃本对话的选择；现在覆盖值只属于单个对话，composer 会将其与
  解析出的模型对账，保留受支持的值，并在对话的模型变更或其回退不支持已保存值时释放过时的值。在同一对话
  中选择模式或模型仍会重置推理努力。([#8698])

- **技能：** data-analysis 技能现在按字面导入名称包含 glob 字符的 CSV。DuckDB 的
  `read_csv_auto` 会展开模式，因此请求 `orders[1].csv` 时会从 glob 匹配到的相邻文件加载行，
  而不是预期文件，分析便运行在错误的数据上。现在加载器会转义该路径，在 DuckDB 2 及以上版本
  传入显式文件列表，在更旧的版本回退到临时别名文件，并为缓存键加盐，使基于展开 glob 构建的
  生成能按需重建；SKILL.md 提示智能体在 shell 中为这类路径加引号。([#8703])

- **技能：** frontmatter 携带无效 YAML 时间戳的技能现在报告为 `structure.invalid-frontmatter`
  阻碍项，而不是使审查器崩溃。对于不存在的日期（如 `2026-02-30`），PyYAML 会抛出普通
  `ValueError`；对于格式错误的显式 `!!timestamp` 值则抛出 `AttributeError`，两者都不在其
  `YAMLError` 处理范围之内，因此异常会逃出 `split_skill_markdown`；现在加载器会把两者都归并进
  其 "Invalid YAML in frontmatter" 消息，而 `"2026-02-30"` 这类带引号的值仍解析为普通字符串。
  ([#8695])

- **子智能体：** 重试的批次条目会保留每次尝试的 token 用量，而不仅是最后一次。`finalize_item` 此前用收尾
  尝试的计数替换条目已存储的 `token_usage`，因此运行过多次尝试（自动或手动重试）的条目只报告其最后一次，
  且异常路径以 `token_usage=None` 收尾，抹掉了已存储的内容。现在每次尝试的计数累加到已存储的总量上；收尾
  抛出异常（例如提交被回滚）的尝试会把其收集到的用量与模型名带入重试；若第一次收尾已提交，释放的租约会使
  第二次调用不写入任何内容，因此不会重复计数。([#8647])

- **调度器：** 一次性任务时间戳现在在 Gateway 边界处规范化。`run_at` 此前按发送原样存储，
  同一时刻可能以不同写法存在，而时间未变的检查比较的是原始字符串——重新保存一个等价写法
  会被计为一次编辑，可能移动执行时间或触发 `scheduler.min_once_delay_seconds` 最小值。现在
  写入与历史读取会把带显式偏移的时刻以 UTC 存储并返回，把不带偏移的时间存储为任务时区中
  的本地墙上时间，因此只改时区会保持相同的墙上时间，无实质变更的编辑也保留原始执行时间。
  格式错误的旧数据行保持可读，而不是使读取失败。([#8675])

- **扩展：** `report-sections` 扩展保留首个包含字面 `#` 的标题。此前重复标题剔除会在比较之前
  从标题文本中移除所有 `#`，因此 `# The C# guide` 这样的首个标题会与标题 `The C guide` 归一化
  为相同形式，即使它并不是标题也会被删除。匹配现在会一次性解析每个标题的 ATX 标记——开头的
  `#{1,6}` 加上可选的结尾闭合井号——并只比较提取出的文本，因此标题内部的井号保持字面原样。
  ([#8576])

- **沙箱：** 受限模式网络 sidecar 的拒绝历史保持有界，并且在策略数据库失效时仍能响应。sidecar
  此前把每个被拒绝的目标都记录在其唯一可写空间（一个 16 MiB tmpfs）上的 SQLite 数据库中，而
  事件表从不删除行，因此请求大量不同主机的沙箱会在几分钟内填满 tmpfs；此后被拒绝的连接只会收到
  裸 TCP 重置而非 403，审批 CLI 也会因同一个已满的数据库而失败。记录现在会在其事务内修剪——先
  删除被取代的行，再按决策时间删除最新的 4000 条已决策行，然后删除最旧的从未展示过的未决行；
  用户正在查看的已展示卡片绝不会被丢弃，持久化的请求方法会截断到 16 个字符，使行数上限同时
  约束字节数。代理处理器中的数据库错误现在仍会带着策略消息返回 403，而不是重置连接；而瞬时的
  策略查询失败则在不记录的情况下失败关闭（fail closed），因此不会创建一张会用限期授权替换既有
  沙箱生命周期授权的审批卡片。([#8670])

- **智能体：** 在主 Agent 运行中，自定义 Agent 的思考与推理努力设置现在胜过网页聊天的模式预设。
  选择 Ultra 之类的模式会把 `thinking_enabled` 与 `reasoning_effort` 作为上下文默认值发送，其
  优先级高于 Agent 自身的配置，因此关闭了思考的仅调度型 Agent 在 Ultra 下仍会推理，而在浏览器中
  为某个对话选择的推理努力会被忽略。优先级现在明确为显式请求 > 自定义 Agent 设置 > 模式预设 >
  运行时默认：Gateway 会给预设提供的字段打上标记（`mode_default_fields`），预设值不能再替换
  显式的 `body.config` 值，也不能延续到省略这些字段的后续轮次；选择模式或模型会重置浏览器对话
  已保存的推理努力。([#8690])

- **技能：** 成员损坏的 `.skill` 压缩包现在以 `400 File is not a valid ZIP archive` 安装，而不是
  `500`。CRC-32 不匹配只会在解压读取成员数据时才暴露，而它发生在曾经是唯一 `BadZipFile` 防线的
  头部级检查之后，因此损坏的下载会以未处理错误的形式漏掉；现在解压失败会归并为同一个客户端
  错误，同时作用于对话工作区与上传两个安装端点，并且不会安装任何内容。([#8685])

- **技能：** 当提供方不返回任何内容、或请求注定无法成功时，`image-generation` CLI 会干净地失败。
  此前 OpenAI 兼容提供方以 `200` 返回零字节、或交回空 data URL 时，会把零字节输出覆盖到既有图片
  上；现在写入会在输出文件被打开之前失败，从而保留原图片。过长的 MiniMax 提示词，以及显式所选
  提供方（`GEMINI_API_KEY`、`MINIMAX_API_KEY`、`IMAGE_GENERATION_API_KEY`）缺少密钥，此前会作为
  图片路径返回并打印到 stdout、退出状态为 0；现在两者都会在联系提供方之前报告到 stderr 并以 `1`
  退出，并且 `ppt-generation` 技能会告知智能体：只有脚本报告成功之后才引用上一张幻灯片。
  ([#8668])

- **技能：** 安装 `SKILL.md` 为目录的压缩包现在返回 `400 Invalid skill: SKILL.md must be a file`，
  而不是 `500`。形如 `test-skill/SKILL.md/notes.md` 的条目此前能通过存在性检查，读取目录会抛出
  `OSError`，安装路由将其报告为 `500`，其详情还会回显宿主机的临时解压路径。两种情况下原本都
  不会安装任何内容。([#8648])

- **输入润色：** 去除模型的代码围栏包裹时不再改写草稿正文。`strip_markdown_code_fence` 此前按
  每个 Unicode 行边界切分，因此在 JSON 字符串值中合法的分隔符——U+0085、U+2028、U+2029——会变成
  真实的换行符，包含它们的围栏草稿会以损坏的 JSON 返回。现在去围栏不再重新拼接行，逐字节保留
  这些分隔符与 `\r\n` 行尾。([#8644])

- **分享：** 对话快照中的 Artifact 链接与内联图片现在保留其查询串与片段。此前消息中链接
  `report.pdf#page=3` 或内嵌 `charts.svg?v=2#detail` 会解析失败：解析器把整个字符串与快照的
  Artifact 清单做匹配，导致图片不渲染、链接落空。现在匹配之前会先把路径从 URL 语法中拆分出来，
  解析出的快照 URL 会重新附上查询串与片段，仅去掉保留的 `download` 参数，使文件内联打开；文件
  仍必须出现在快照清单中，外部图片继续保持拦截。`web_fetch` 的可读性回退也改用真正的 HTML
  解析器解析整文档结果，因此脚本或注释中的 `<body>` 示例不再触发该回退。([#8626])

- **沙箱：** 沙箱工具把容量耗尽报告为可重试错误，而不是笼统的沙箱失败。此前当资源池繁忙、容量
  服务不可用或仍在初始化、或提供方正在关闭时，`bash`、`ls`、`glob`、`grep`、`read_file` 与
  `write_file` 会返回纯文本的 `Error: ...`，模型无法判断该失败是暂时的，只能立即不断重试。现在
  它们会返回携带 `retry_after_seconds` 的结构化 `capacity` 结果，以及一个 `retry_later` 动作，
  其提示是先等待，若问题仍然存在则让用户稍后再试。([#8608])

- **技能创建器：** 独立初始化器现在会在创建任何文件之前，于所有平台上拒绝 Windows 保留设备名
  （`con`、`prn`、`aux`、`nul`、`com1`-`com9`、`lpt1`-`lpt9`）。名为 `nul` 或 `com1` 的技能此前
  能通过名称语法检查，并创建出 Windows 无法打开或删除的目录；`SkillStorage` 创建本来就拒绝这些
  名称。([#8638])

- **Artifact：** 不带成员路径的 `.skill` 压缩包请求（`.../sample.skill/`）现在返回 `404`，而不是
  空文件。此前压缩包查找的回退会匹配压缩包的第一个目录条目，并以该目录的空主体返回 `200`；
  现在未指定成员的请求会在查找之前被拒绝。([#8629])

- **前端：** 在聊天中或通过 API 创建的一次性任务时间戳，现在在网页表单中保留其秒数。此前 UI
  解析 `2026-12-07T09:00:30` 这类本地时间戳时只转换其分钟部分，表单显示并回存 `09:00:00`，悄然
  改动了执行时间；现在亚分钟精度（包括已存储的 `09:00.5`）能在时区转换后保留。同一变更还使
  `web_fetch` 的整文档回退在有或没有来源 URL 时都会因显式的文档包裹而触发，保留相对链接目标，
  并使提取出的 SVG 图表标题保持原样。([#8627])

- **子智能体：** 取消批次现在用一条批量 `UPDATE` 标记其条目，而不是加载每个未终结的行并加
  `FOR UPDATE`、再在 Python 中逐行写入。对大批次执行取消会把所有这些行锁持有整个往返；批量
  语句一步提交相同的最终状态——条目置为 `cancelled` 并附 `Cancelled by user`、租约清空、终结
  结果保持不变。([#8623])

- **沙箱：** 被替换的 BoxLite 盒子迟到的终结性失败不再破坏其替换者。提供方的终结失败回调此前
  仅以逻辑沙箱 id 作为键，因此盒子失败时已在途的命令可能拆毁后续 `acquire` 为该对话重建的健康
  盒子，使下一次工具调用无缘无故失败。回调现在绑定到发起它的适配器实例，只让其所属的活跃或
  预热代际失效。([#8621])

- **技能：** 当提供方返回空下载时，`video-generation` CLI 不再破坏既有视频。此前零字节响应
  （例如 HTTP 204）会直接写入输出文件，把已有视频截断为零；现在下载会在输出文件被打开之前以
  错误失败，因此原视频保持原位，也不会留下空文件。([#8614])

- **acp：** 已配置的 ACP 智能体现在确实运行在所配置的模型上。此前 `acp_agents.<agent>.model` 作为
  `new_session` 关键字参数传入，而大多数智能体会忽略它，因此无论 `config.yaml` 写了什么，会话都
  以智能体的默认模型启动。现在工具会在会话打开之后再选择模型——通过智能体声明支持的 `model`
  配置项（`set_config_option`），当智能体不暴露配置项时退回旧的 `set_session_model` 调用——并
  校验智能体确认了该选择；未声明或未确认的模型会使调用失败，并提示查看
  `acp_agents.<agent>.model`。([#8600])

- **客户端：** 内嵌 `DeerFlowClient` 的运行现在遵循推理努力设置。此前已保存 Agent 的
  `reasoning_effort` 从未被读取，逐调用的取值也没有路径传入模型，因此无论配置如何，内嵌运行
  总是使用模型档案的默认努力档位。现在客户端会把调用 configurable（或已保存的 Agent 配置）中的
  `reasoning_effort` 传入 `create_chat_model`，并将其纳入 Agent 缓存键，因此更改档位会重建图。
  可向 `chat()` 或 `stream()` 传入 `reasoning_effort="low"`、`"medium"` 或 `"high"`；显式 `None`
  使用档案默认值，并发调用各自保留自己的有效档位。([#8597])

- **运行时：** 达到步数上限且检查点处于空闲状态的运行现在正常完成。即使当前图调用已经结束——
  没有待执行的步骤、任务或中断——LangGraph 仍会在步数边界抛出 `GraphRecursionError`，因此已产出
  最终答案的运行会以 `error` 与 `stop_reason: "recursion_capped"` 结束。现在 worker 会把上限处的
  检查点与当前调用的 id 比对，并通过运行的根回调照常记录完成；仍有剩余工作的运行保留
  `recursion_capped` 错误，并列出其未投递的输出。([#8593])

- **沙箱：** 全新的 OpenSandbox 运行把沙箱获取推迟到第一次沙箱工具调用，与 AIO 的惰性初始化
  一致。此前带有显式 Agent 技能列表（包括空列表）的运行，即使从未运行沙箱工具，也会在运行
  开始时获取远程实例。OpenSandbox 选择加入延迟（`supports_lazy_agent_skill_isolation`），因为
  `acquire` 会在新的与预热的远程实例上安装该对话准备好的技能视图，并先清空旧视图，确保上传
  失败绝不会把共享视图或其他 Agent 的文件留在停驻的预热远程上。当上传已占用或正在初始化该
  对话的远程实例时，提供方会报告（`requires_eager_agent_skill_sync`），运行保持急切获取与严格的
  `sync_agent_skills`，因此策略限定作用域的运行不会继承上一个视图。([#8590])

- **前端：** 主聊天的发送按钮在所有状态下都播报本地化名称。此前输入框空闲时，它会回退到组件库
  的英文 `Submit` 标签，而不是工作区语言；现在它通过 i18n 解析为 `Send`（zh-CN 中为 `发送`），
  流式传输、禁止停止与禁止发送的提示及 `aria-label` 对屏幕阅读器保持本地化。([#8588])

- **技能：** 智能体的 `skill_manage` 工具现在与 Gateway 技能路由使用相同的逐所有者自定义技能
  变更锁（进程锁加 sidecar flock，已移至 `deerflow.skills.mutation_lock`），在单个 Gateway 进程内
  以及共享 home 卷的多个进程之间都生效。此前该工具只持有自己进程内的逐技能锁，因此对同一技能的
  工具编辑与路由编辑可能交错：一方在记录过期 `prev_content` 的同时覆盖另一方，被覆盖的修订会从
  回滚遍历的历史链中丢失。该工具在安全扫描之后取锁，并重新读取扫描所依据的内容，因此当
  `SKILL.md` 在扫描期间被更改时补丁会被拒绝，`write_file` 不会重建期间被删除的技能，`create`
  不会覆盖期间被创建的技能。([#8568])

- **沙箱：** 取消 AIO 沙箱命令时，现在会终止该命令的剩余部分。持久 shell 与 `bash.exec` 是在
  bash 启动之后才导出取消标记的，因此 shell 自身的环境里没有它，只终止被标记子进程的清理逻辑
  会让 bash 继续执行 `;`、换行、循环、管道或子 shell 命令中剩余的语句。清理逻辑现在先向包含
  被标记进程的进程组中的每个进程发送 SIGINT，与 Ctrl-C 的行为一致：交互式 shell 会丢弃该行的
  剩余部分并保留其 cwd 与导出变量，一次性的 `bash -c` 直接退出；进程组不会跨会话，因此只有
  运行该命令的 shell 会受到影响。([#8566])

- **技能：** 自定义技能历史记录现在在逐文件锁（`locked_history_file`）下整体追加，读取方以共享
  模式取锁。此前 `append_history` 把 JSON 记录与其 LF 终止符分成两次无锁写入，因此大记录（两条
  SKILL.md 修订就会超出文件缓冲区）可能与不共享变更锁的另一写入方的记录交错——`skill_manage`
  工具、技能路由，或第二个 Gateway worker。随后 `read_history` 会拒绝拼接出来的行，技能的历史
  与回滚路由持续失败。操作镜像在其读取、检查与追加的周围使用同一把锁。([#8557])

- **项目：** 项目名称、文档架文档名称与文档架摘要在渲染出的 `<project>` 块与文档架索引中会
  折叠为单行，因此成员可设置的不可信文本中的行边界（`\n`、Unicode 行分隔符 `U+2028` 及其他 `str.splitlines` 分隔符）
  无法再把攻击者选定的行推入框架块，或伪造多余的 `- id=…` 索引条目。仅靠属性转义无法消除行
  边界。([#8521])

- **HITL：** 禁用 `hitl_approval` 的 Gateway 会在启动时发出显著警告：工具调用可能在没有运行时
  人工审查的情况下执行，警告中指明 `hitl_approval.enabled` 键与配置指南。默认关闭的行为不变；
  此前智能体在没有审批中间件的情况下运行工具，且日志中没有任何内容对此做标记（#8431）。
  ([#8440])

- **智能体：** 即使存在同名的无效兄弟调用，工具结果也会与其 ID 畸形的工具调用配对。悬空工具
  调用中间件中的认领现在是两级的——先认领可执行条目，再以无效条目兜底——因此无效的同名兄弟调用
  既不能让唯一可执行的调用显得有歧义，也不能夺走可执行调用本可认领的结果；而无效调用的真实
  结果仍会作为其实参错误占位符保留。轮次完整性计数也与已分配结果统计同一群体，因此全部都
  有着落的轮次保持按位置配对，而不是把每个可执行层的匹配都标记为有歧义、并用错误占位符替换
  其真实结果。([#7822])

- **nginx：** 在 Docker、本地开发与 Helm 的 nginx 配置中，对话上传与项目文档的代理 location 把
  `client_max_body_size` 从 100M 提高到 101M。Gateway 默认的 100 MiB 上传上限只统计文件字节，而
  nginx 的限制还要承载 multipart 头与边界符，因此两个合法的 50 MiB 文件会在 Gateway 应用自身
  限制之前返回 413。测试断言代理上限覆盖 Gateway 最大值加上 multipart 框架开销；
  `config.example.yaml` 也说明 `uploads.*` 可在运行时配置，而 nginx 上限是静态的。([#8580])

- **飞书：** 富文本 post 消息保留其链接与代码块。飞书会把含超链接或代码块的消息作为 post 发送，
  而解析器此前只保留文本元素与附件占位符，因此智能体收到的问题缺少链接或代码。`a` 元素渲染为
  `[text](url)`（当文本就是 URL 时渲染裸 URL，标签中的方括号会被转义，含括号或空格的 URL 会
  包裹在 `<...>` 中）；`code_block` 元素渲染为带语言标注的围栏块，围栏比代码中任何反引号串都
  长，且从独立的一行开始。([#8574])

- **技能：** 空闲的技能投影锁条目会在最后一个持有者或等待者释放后被回收。`_process_locks` 此前
  为每个被投影的路径永久保留一个 `threading.RLock`，因此长期运行、投影大量对话的 Gateway 会
  累积永不释放的锁与内存。等待者引用计数让并发调用方在该锁存在期间共用同一把锁。([#8564])

- **基准测试：** 沙箱基准的 `BenchmarkOpenSandboxProvider.destroy()` 现在会在调用
  `_invalidate_sandbox()` 之前，于提供方锁下查找活跃或预热的 `OpenSandboxSandbox` 实例；该方法
  自 #8507 起接收实例而非 `sandbox_id`，因此基准清理不再对当前提供方失败。([#8561])

- **沙箱：** 本地沙箱的 `grep` 现在会在缩短匹配行之前，把行内的挂载宿主路径改写为对应的
  `/mnt/...` 虚拟路径，拼写与存储时一致。`write_file` 会把宿主路径存进代码文件，以便脚本在宿主
  解释器下运行，而 grep 此前只转换匹配路径本身，因此这类文件中的每个命中仍然显示宿主路径，
  包括用户主目录与对话目录。Bash 输出与 `read_file` 保留其既有的反向解析。([#8556])

- **客户端：** `write_file` 的预算提示现在反映内嵌客户端的有效模型输出预算：聊天模型会在工具
  组装之前构建并传入 `get_available_tools`，因此工具描述中的 `PER-RESPONSE BUDGET` 说明与 Agent
  模型档案及 `when_thinking_disabled` 覆盖之后的模型真实上限一致，而不再总是描述档案的基础
  `max_tokens`。([#8545])

- **网关：** 编辑重放、重新生成与分支创建通过遍历检查点谱系来定位重放基点，不再施加与
  `max_recursion_limit` 挂钩的深度上限，因此在超长运行之后编辑某一轮不会再因遍历步数耗尽而
  失败。分支与重放查找共享 30 秒时限：超时会记录日志，并以 `Timed out resolving the checkpoint
  before the target user message` 返回 HTTP 504；显式谱系若在基点之前结束、或包含环或无效链接，
  会直接失败；只有未记录父链接的检查点头才可以走按时间的兼容扫描。([#8544])

- **MCP：** 返回 `structuredContent` 且 `content` 列表为空的 stdio MCP 工具，现在会把其 JSON
  结果以模型可见文本的形式暴露；此前这样的成功结果到达模型时完全没有任何内容。JSON 字符串值
  内的宿主文件路径会获得与文本结果相同的 `/mnt/user-data/...` 转换，工具工件保留原始 JSON。
  已有内容块的结果保持不变，错误仍按常规错误处理。([#8542])

- **智能体：** 配置为 `supports_vision: false` 的模型会收到文本占位符，用以替代 MCP 工具返回的
  图片块，涵盖标准 `image` 块、旧式 `image_url` 块以及原生 OpenAI Responses 的 `input_image` 块；
  此前图片会原样进入请求，纯文本模型可能拒绝该调用。其余结果文本保持可用，原始图片仍保留在
  工具消息与检查点中，OpenAI Responses 请求会重放投影后的消息，因此在切换到纯文本模型后，
  提供方看到的是占位符。([#8539])

- **沙箱：** 当异步沙箱工具在沙箱初始化期间因意外错误失败时，错误净化（通过 `Path.exists` 与
  `os.path.realpath` 做路径掩蔽）会在 worker 线程中运行，而不是在事件循环上运行，因此处理该
  失败不再可能阻塞 Gateway 循环。错误文本保持不变。([#8537])

- **Artifact：** 消耗追踪会跳过 reducer 会拒绝的已存储工件行（`handle` 缺失、为空或非字符串），
  并把非列表的 `consumed_by` 视为空。此前注册表以 `entry["handle"]` 为键，当某个对话的检查点
  携带这样的行时，其后的每次模型调用都会从 `before_model` 抛出 `KeyError`；调用方写入的字符串
  `consumed_by` 还会变成单字符列表。([#8525])

- **记忆：** 访问者的记忆不再记录分享者的细节。当对话从被分享的对话复制而来时，询问相关内容
  会让助手复述分享者的内容，提取过程还会把这些细节存为访问者的事实。分享导入现在会标记被
  复制的轮次，并把分享来源写入由服务端持有的 `imported_history` 状态通道——分支会复制它，压缩
  会保留它，记忆捕获会读取它；提取把从副本中重复出现的细节视为他人的内容。在此变更之前导入
  的副本会在运行前迁移；导入检查点无法读取的副本会记录为未解决，在迁移成功之前其轮次会被
  记忆捕获跳过；客户端无法写入该通道。([#8474])

- **沙箱：** `sandbox.environment` 只有在 Provisioner 转发时才会到达 Kubernetes 沙箱 Pod：旧版
  Provisioner 会忽略该映射并按镜像默认值启动 Pod，而 Provisioner 会拒绝的映射只在第一次创建
  沙箱时以裸 422 暴露，此时 `/health/ready` 仍报告就绪。Provisioner 现在接受该映射（至多 32 个
  操作者条目，名称匹配 `[A-Za-z_][A-Za-z0-9_]*` 且不超过 64 字符，取值最长 1024 字符，在到达
  API 服务器之前先转义）；Gateway 在启动时施加同样的限制，因此无法投递的映射会终止进程并指名
  `sandbox.environment`；既有 Pod 保留其创建时的环境。([#8370])

- **智能体：** 在最后一次 `write_todos` 调用之后被修改的 todo 列表（例如恢复运行时被编辑的
  已批准计划）会重新展示给模型，而不再被静默跳过；过期的注入提醒会原地刷新，或在可见调用
  已展示当前列表时被移除。注入提醒会打上中间件来源标记，调用方编辑过的 todo 文本会在渲染前
  被中和，从而无法伪造框架标签。在来源标记出现之前持久化的提醒会被迁移或取代，而不是与新提醒
  并存；显式清空列表时，带标记的清空状态提示只在被取代的非空写入仍然可见时保留；只在 reminder
  标签中包裹文本的隐藏调用方消息不会被当作带标记之前的提醒；todo 条目作为数据渲染在框架块
  之后，而不是块内。([#8168], [#8171])


- **harness：** 循环检测改为比较工具返回的数据，而不是其 `ToolMessage` 的逐调用字节。
  langchain-core 的 `create_*_block` 辅助函数会给每个内容块打上新的 `lc_<uuid>` id（每个 MCP
  结果都有），而被 `ToolOutputBudgetMiddleware` 外置的输出会被替换为指向逐调用文件的预览，因此
  完全相同的重复调用永远无法匹配到更早的调用，警告与强制停止从未触发，卡住的运行会一路走到
  递归上限。标准内容块 id 会从指纹中剔除，其他字典中的 `id` 仍是数据的一部分，替换项的
  transform-trail 条目会为其替换的输出记录 `source_sha256` 以供比较。([#8531])

- **acp：** ACP 智能体启动器会在智能体启动之前完成解析，`bin/mcode` 这类相对 `command` 现在从
  Gateway 工作目录解析，而不是原样交给 spawn——此前它指向 ACP 工作区，可能失败或运行错误的
  文件。裸命令与绝对路径的启动器仍会针对子进程将看到的 `PATH` 解析 Windows `PATHEXT` 垫片；
  无法启动的已配置路径会报告文件是否存在、Gateway 账号能否执行它。智能体的 stderr 会被排空而
  不保留，因此只有退出状态进入 Gateway 日志。([#8524])

- **飞书：** 启用渠道连接后，话题与卡片回复会留在其所属对话上。已绑定发送者的话题与卡片别名
  改为与连接一同存储，而不是存入共享的渠道存储，因此 `/new` 之后，普通话题消息与命令跟随新
  对话，而对早期回答卡片的直接回复继续其原线程。待处理的澄清与入站文件批次按发送者的连接
  身份匹配；未绑定的飞书聊天把话题保存在独立的 `feishu-unbound` 命名空间中（混合部署升级后，
  其较早话题的回复会开启全新的对话）；启用连接时，若没有可用的连接仓库，飞书会拒绝启动。
  ([#8523])

- **调度器：** 对话调度操作现在要求所有者账号处于活跃状态。能力检查此前会校验所有者的 id、token 版
  本、setup 状态和角色，却不检查 `disabled` 标志，因此被停用账号的既有授权仍能创建、暂停或移动定时任
  务；现在账号不再活跃时，Gateway 会返回 `authority_expired`。([#8522])

- **客户端：** `chat()` 不再序列化其从未使用的完整状态快照 `values` 事件；内嵌客户端直接驱动内置流，
  只有 `stream()` 会发出 `values`。此前每个图节点结束时都要在 `chat()` 路径上付出消息序列化的开销。
  绑定到其他客户端的 `stream` 包装器或委托仍会原样收到被委托的事件。([#8518])

- **智能体：** 从检查点恢复的 Artifact 展示行，如果不是对象，或缺少非空字符串 `handle` 以及字符串
  `artifact_type`、`display_name` 和 `tool_name`，会在注册表与持久上下文投影工具 Artifact 时被跳过，
  因此恢复的对话不再渲染不可用的行或在投影时失败。已存储的 Artifact 不受影响，省略计数只计入可用行。
  ([#8511])

- **客户端：** 内嵌的 `DeerFlowClient` 现在遵循具名智能体已保存的模型配置。此前每次运行都使用全局
  默认模型及其默认采样参数；现在在没有设置构造函数或单次调用的 `model_name` 时，客户端会解析该智能体
  保存的 `model`，名称为空或已被删除时回退到全局默认值，且该智能体的 `model_settings` 采样覆盖会作用
  于所选模型。编辑已保存的模型配置后，请调用 `reset_agent()`。([#8509])

- **OpenSandbox：** 迟到的终态失败回调不再能销毁替换后的沙箱。提供方此前仅以 `sandbox_id` 作为失效
  键，因此当一个对话的 OpenSandbox 在同一逻辑 ID 下重建时，来自失败实例的迟到回调会把替换实例从活跃
  注册表或预热池中弹出，并销毁其远程资源；现在失效操作只会驱逐仍持有报告失败的那个实例的条目。
  ([#8507])

- **沙箱：** 基于 Redis 的沙箱所有权支持 Redis Cluster。`sandbox.ownership.redis_mode: cluster` 配
  合 `redis_cluster_nodes` 种子会为所有权存储和 E2B 容量台账构建 `RedisCluster` 客户端，因此集群端点
  不再以单机模式的错误失败；集群模式要求提供种子 `redis_url`，且仅支持数据库 0。Gateway 在启动时于事
  件循环之外预热提供方，使槽位发现从不在请求处理器内冷启动，且沙箱的 SIGHUP 清理在预热之后依然有效。
  ([#8505])

- **沙箱：** 本地提供方现在只提供服务区文件工具，不再执行 shell 命令。`sandbox.allow_host_bash` 已
  废弃并被忽略：本地提供方总是拒绝智能体的 Bash 并给出迁移指引，而不是沿用那个在 Gateway 宿主上运行
  子进程、绕过受管路径映射并强制逐智能体技能视图失败关闭的显式开关。shell 命令需要隔离的提供方，例如
  `AioSandboxProvider`。([#8494])

- **基准测试：** `bench_provider.py --provider aio-docker` 现在遵循由 `DEER_FLOW_CONFIG_PATH` 选定
  的 YAML 中 `sandbox.environment` 的 AIO 服务开关（`DISABLE_CODE_SERVER`、`DISABLE_JUPYTER`，以及
  `DISABLE_BROWSER`、`DISABLE_MCP_BROWSER`、`DISABLE_NODEJS_REPL` 和 `DISABLE_VNC`），因此 Docker 生
  命周期运行可以比较不同的服务配置，而不是总是运行镜像的默认值。每个 JSONL 行会在
  `aio_service_profile` 中记录请求的覆盖项（无覆盖时为 `image-defaults`），汇总按其分组。([#8493])

- **事件：** `DbRunEventStore` 不再为其写入过的每个线程无限期固定一把写锁。此前一个按线程的强 pin
  与弱注册表并存，且只能由 `delete_by_thread` 释放，因此每个从未删除的线程都会在进程生命周期内保留一
  把锁及其 id；仅靠弱注册表就足以在持有者或等待者引用期间保持锁代际存活，JSONL 存储正是这样做的。
  ([#8483])

- **jina：** `web_fetch` 会把 Jina 的终态 HTTP 状态传给 harness 做错误分类，而不是把每一次失败都压
  平成 `Error:` 字符串。超长响应保留其收到的状态码；HTTP 401 时，工具结果会指向 `JINA_API_KEY`，并建
  议智能体改用其他可用来源或报告此次抓取的限制。([#8450])

- **沙箱：** boxd 机器只在其最后一次认领被释放时才会停入预热池。同一作用域内两个重叠的 acquire，第
  一次 release 此前无论如何都会把共享机器停入池中，在第二个认领方回合进行到一半时镜像其输出，并让另
  一个调用者把机器从其下方重新认领走（#8382）。本地沙箱 ID 现在包含机器代际，因此过期的释放无法消耗
  替换实例的认领。([#8391])

- **技能：** 自定义技能回滚请求中的 `{"history_index": true}` 此前被当作索引 `1` 接受并静默恢复到
  该版本，而不是被拒绝。布尔值现在会以 `422` 校验失败，而整数字符串和整型浮点数仍会被强转，小数浮点
  数仍然失败。([#8363])

- **Slack：** 被限流的 `chat.postMessage` 回复现在遵循 Slack 的 `Retry-After` 提示。共享重试循环此
  前只等待 1s/2s 的退避然后就丢弃回复，而 WebClient 的默认处理器完全不重试 429。现在延迟取退避与提示
  中较长者；由于出站发送在共享的入站 worker 上内联执行，超过 15s 的提示会放弃发送并给出警告，而不是
  占住一个 worker，且发送绝不在 Slack 允许之前重试。([#8266])

- **持久化：** `ThreadMetaRepository.update_status` 把所有者条件放进 UPDATE 语句本身。此前所有权检
  查是一次单独的读取，随后按仅 `thread_id` 为键执行更新，因此在此期间被转移到另一个所有者的对话行会
  收到第一个所有者的状态；现在检查与写入合并为一条语句。([#8486])

- **GitHub：** Webhook 触发的运行不再获得铸造的 GitHub App installation token。通道的运行策略此前
  向每一次投递注入 `run_context["github_token"]`，把 webhook 准入绑定到 App 凭证上，并把沙箱
  `gh`/`git` 的访问上限限制在 token 一小时的 TTL 内（长运行场景）；智能体现在通过为该智能体配置的 GitHub
  工具行动，webhook 准入保持与工具认证无关。事件提示语说明仓库操作应使用已配置的 GitHub 工具，GitHub
  事件驱动智能体指南涵盖了该设置。([#8485])

- **记忆：** DeerMem 进程内的已解析文档缓存上限为 256 个作用域，按最近最少使用优先淘汰。
  `FileMemoryStorage` 此前为其读取过的每个（用户，智能体）作用域保留一份深拷贝文档且没有上限，而
  `GET /api/memory` 接受任何格式合法的 `agent_name`，因此单个用户可以在进程生命周期内每次请求增长一
  个文档。被驱逐的作用域会重新从其文件读取。([#8480])

- **运行时：** 排队或转向一个运行输入（`POST /api/runs/{id}/inputs`）不再推进全局运行变更时钟。
  `mutate_run_inputs` 此前分配一个时钟位置又将其丢弃，只写入 `run_inputs_json`，因此每条排队消息都要
  针对数据库中所有运行变更串行化，去争夺一个没有任何 changed-run 游标会观察到的位置。追加仍然通过
  `BEGIN IMMEDIATE` 提前获取 SQLite 写锁，因此并发追加不会丢失条目。([#8479])

- **记忆：** 因 DeerFlow 用户不是 `owner_user_id` 而被拒绝的 OpenViking 记忆写入，现在遵循配置的写
  入失败策略。此前拒绝会在查询策略之前抛出 `MemoryManagerError`，因此在默认 `write: log_and_drop` 下，
  答案已经生成之后，after-agent 钩子与压缩前刷写会在该用户的每一轮都失败；被拒绝的写入现在记录日志
  （不含消息内容）并丢弃，而 `write: raise` 仍然抛出。所有者检查仍然在任何 OpenViking 调用之前执行。
  ([#8475])

- **客户端：** 具名智能体的 `tool_groups` 配置现在会选定其工具。`_ensure_agent` 此前忽略已保存的设
  置，因此每个符合条件的组工具都会到达模型，无视该智能体的限制，且被委托的运行缺少 `tool_groups` 元
  数据。这些组还会加入智能体缓存键，因此编辑已保存的配置会在 `reset_agent()` 之后生效。([#8472])

- **OpenSandbox：** 对不存在文件的 `read_file` 现在抛出 `FileNotFoundError`，与 `LocalSandbox` 的
  契约一致，而不是返回 `Error:` 字符串并以 ERROR 级别记录日志。先读后写门此前无法区分尚不存在的文件
  与不可读的文件，因此智能体写入的每个新文件都会记录一条错误，且该门不得不失败放行。租约续期返回的
  404 会保留沙箱自身的错误，因此已死的沙箱绝不会被报告为缺失文件。([#8470])

- **钉钉：** Markdown 回退现在按等长反引号定界符匹配同一行内的代码段，因此 ``a`b`` 这样的多反引号
  段会转换为一个加粗串，而不是在内层反引号处被拆分。非空段两端各丢弃一个 ASCII 填充空格，遵循
  CommonMark。([#8469])

- **飞书：** 卡片 markdown 重写现在识别多反引号内联代码段，因此双反引号段内的 markdown 示例（如
  ``![a](b)``）会作为字面文本保留，而不是其图片标记被重写。段定界符按完整且等长的反引号串匹配；此前
  单个反引号的模式会拆分这类段，让图片重写改动代码内部的内容。([#8460])

- **OpenSandbox：** 新建与回收的 OpenSandbox 会在 acquire 之前或回合完成之前上传已启用的技能视图和
  该运行的逐智能体技能投影，因此从预热池取出的沙箱不再暴露上一个智能体的文件或过期的技能集；列表为空
  的显式 Agent 策略会发布空视图。分阶段上传保留包内的相对链接，拒绝技能根目录或其祖先中的符号链接，
  上传失败会把沙箱停出其作用域的预热池，而不是提供不确定的技能视图；setup 或发布失败会丢弃该沙箱。
  ([#8451])

- **摘要：** 压缩现在会拒绝被模型输出 token 上限截断的摘要，包括原生 Ollama 的
  `done_reason: length`，而不是把对话压缩成一份截断的摘要。部分响应会被丢弃并尝试运行模型回退；当没
  有候选能产出完整摘要时，跳过压缩并为该轮保留活跃历史。([#8437])

- **钉钉：** 以字面反斜杠结尾的 markdown 表格单元格不再吞并下一个单元格。拆分器的单字符 lookbehind
  此前把 `\\|` 的第二个反斜杠读作转义并让竖线保持完整；现在反斜杠转义按成对消耗，因此只有未转义的竖
  线会结束一个单元格。([#8429])

- **运行时：** 在 `POST /api/threads/{id}/history` 上用 `before` 游标翻页对话历史时，此前只返回游
  标自身所在的检查点，因为 saver 在 `list()` 中按 `checkpoint_id` 精确匹配。现在游标是遍历的包含性起
  点，且被检查点保留策略删除的游标会从第一个尚存的更早检查点开始这一页。([#8398])

- **MCP：** 对已断开 MCP 会话的清理现在最多等待 `SESSION_CLOSE_TIMEOUT`（5s），而不是无限等待：此
  前卡住的拥有方 teardown 会永远占住那次失败的工具调用。超时时清理任务被取消但仍受 `_teardown_tasks`
  监管，调用者会收到原始的传输错误。([#8378])

- **Todo：** 缺少调用 id 或 id 非字符串的 `write_todos` 调用会使运行中止——基础 `TodoListMiddleware`
  和工具节点会从 `tool_calls[*]["id"]` 为每个调用构建一个错误 ToolMessage——而空 id 或重复 id 创建出
  的结果是下一个请求无法寻址的。`TodoMiddleware.after_model` 现在为这类调用生成合成 id，并在结构化调
  用与提供方自身的界面（`additional_kwargs.tool_calls`、`tool_use` 块）中改写它们，同时保留同一响应
  中其他调用已占用的 id；格式良好的 id 不受影响。([#8354])

- **沙箱：** bash 工具此前用 POSIX 风格的 `cd '<workspace>' &&` 前缀把相对路径锚定到对话工作区，而
  Windows 本地沙箱无法运行它：7 之前的 Windows PowerShell 拒绝 `&&`（`InvalidEndOfLine`），cmd.exe 则
  保留单引号并寻找字面名为 `'<path>'` 的目录，因此每个 `bash` 调用都在命令执行之前失败。现在前缀按将
  要运行它的 shell 构建（PowerShell 用 `Set-Location -LiteralPath '...' -ErrorAction Stop;`，cmd.exe
  用 `cd /d "..." &&`，后者还会把工作区作为其进程工作目录），且工作区缺失时会中止命令，而不是从继承
  的 cwd 运行。([#8323])

- **历史：** 任务历史保留不再驱逐下一个检查点仍引用的批次。过期逻辑此前按存储的新近度保留最新批次，
  但重新捕获会把它的引用移到返回的检查点更新末尾，因此下一个检查点点名的批次可能在那个检查点保存之前
  就被删除，其读取随后报告 `partially_expired` 或 `unavailable`。现在每次捕获保留自己的批次加上来自
  输入检查点的最新引用，剩余槽位按最新优先填入其他存储批次；存储的新近度保持不变，因为该更新可能被丢
  弃。([#8278])

- **运行时：** 缓存的增量历史 saver 不再仅按 `task_id` 重新排序检查点的待处理写入。规范顺序是
  `writes_sort_key(task_path, task_id, idx)`，因此在扇出超步上任务路径顺序与任务 id 顺序不同时，缓存
  历史会与内层 saver 的权威遍历不一致，顺序敏感的 reducer 会从缓存重建出不同的值；现在写入按
  `get_tuple()` 对所有受支持后端本就返回的顺序获取。缓存格式版本升到 2，因此基于 Redis 的部署会孤立
  按旧顺序合成的条目，而不是在 TTL 过期前一直提供它们，且对话清理会清除这类遗留历史。([#8243])

- **网关：** 定时任务的 `end_at`，或一次性调度的 `run_at`，若在本地时区有效但溢出 UTC 范围，会返回
  指明字段的编码 `422 invalid_request`，而不是以 500 失败。`resolve_end_at` 此前只映射 `ValueError`，
  因此接近 9999 年的墙上时间在 UTC 转换中越过 `datetime.max` 时抛出的 `OverflowError` 会逃过准入。
  ([#8465])

- **记忆：** DeerMem 的全量检索索引重建现在只遍历记忆桶（`agents/*/facts` 和
  `users/*/agents/*/facts`）。此前它会在存储根下匹配 `**/facts/**/*.md`，而存储根是运行时主目录，也
  存放每个对话可被沙箱写入的工作区，因此沙箱写到 `workspace/agents/{agent}/facts/` 下的一个形似事实
  的文件会被索引进该用户的作用域：`memory_search` 会提供它，它从不出现在规范记忆中，`delete_fact` 会
  留下该行，且每次重启都会重新索引它。`facts/` 目录下的其他工作区文件不再记录解析 traceback，也不再
  计为失败的事实。([#8463])

- **视频生成：** MiniMax 的提交、状态轮询与文件查找会在配置的 API 来源内跟随最多五次 HTTP 307 或
  308 重定向，并保留请求方法与请求体。在重定向不再被盲目跟随之后，`MINIMAX_API_HOST` 以重定向应答的
  部署此前会以 `Unexpected HTTP status 307` 失败；改变 scheme、主机名或有效端口的重定向会在请求发送
  之前被拒绝。([#8458])

- **技能：** `skill-creator` 脚本会校验它们创建和打包的内容。`init_skill.py` 拒绝超过 40 个字符或
  不符 hyphen-case 的名称，并要求技能目录是所请求路径的直接子目录；`package_skill.py` 只归档常规文件
  （跳过符号链接与 junction，且 `SKILL.md` 必须是常规文件）并在 stderr 上报告错误。([#8444])

- **模型：** DeepSeek 模型（`langchain_deepseek:ChatDeepSeek` 与
  `deerflow.models.patched_deepseek:PatchedChatDeepSeek`）在标准
  `prompt_tokens_details.cached_tokens` 字段缺失时，会在同步、异步与流式调用中把提供方原生的
  `usage.prompt_cache_hit_tokens` 保留为 `input_token_details.cache_read`；lead-agent 日志与子智能体
  用量交接保留该计数，用于按模型的缓存感知成本估算。显式的标准计数（包括零）仍然优先。([#8428])

- **模型：** 带 `Retry-After` 提示的提供方 429 现在会延长其配额组的共享请求准入冷却时间，即使失败
  的调用已经耗尽其重试预算，因此组内其他配置会停止向同一限流派发。`RequestAdmission.defer_for` 会延
  长派发计划而不撤销在途请求，且后来的更短提示绝不会缩短既有的暂停。([#8427])

- **中间件：** 排队提示在空模型响应后的重试中得以保留。`LoopDetection`、`TokenBudget`、
  `ToolProgress` 和 `Todo` 此前只在被包装调用抛出异常时才重新入队其提示，但
  `LLMErrorHandlingMiddleware` 还会通过再次运行内层包装来重试空的停止响应，因此重试发出时缺少提示，
  且（已标记为已警告的）循环/token 预算警告从未展示。现在每个包装在空停止响应时也会恢复其提示。
  ([#8424])

- **飞书：** 带 URL 目标的 markdown 图片标记（`![alt](url)`）会让飞书以 230099/11310 拒绝卡片（“卡
  片包含图片但未传入 imagekey”），而且由于卡片会为每个流式快照打补丁，之后每次更新也都失败，回复在标
  记之前的文本处被截断。现在该标记在卡片构建之前被重写为链接，围栏块、内联代码段和尚未闭合的围栏保持
  字面；澄清按钮卡片应用同样的重写。([#8423])

- **分享：** 通过分享导入复制进对话的消息，现在会带上服务端持有的 `deerflow_imported_history` 键标
  记，并在每次运行后的记忆捕获与压缩前刷写中被跳过，因此分享者的陈述不再变成关于访问者的事实。在标记
  机制存在之前导入的副本会在运行准入时仅从副本的根检查点起标记，保持所有者自己的轮次仍可参与记忆，且
  Gateway 会从客户端输入中剥离该键。([#8422])

- **前端：** 工作区侧车发送按钮现在播报其本地化的无障碍名称（来自 `sidecar.send` 的 `aria-label`），
  而不是提交组件的默认标签，因此屏幕阅读器在每个语言区域都能报告正确的文本。([#8418])

- **运行时：** Artifact 交付强制现在只作用于参与过 Goal 的运行。自 #4494 起，在 `outputs` 下留下工
  作文件或本地副本的普通运行会以错误结束，即使任务已经完成；现在普通运行把交付裁定记录为
  `enforcement: advisory`，同时回执与工作区变更仍然可见，且 Goal 状态的瞬态读取失败不再把交互式 Goal
  运行的交付降级为 advisory。([#8410])

- **沙箱：** 显式的 `glob` 模式与 `grep` 文件过滤器现在可以触达用户数据挂载之外的数据目录，例如
  `logs/*.txt` 或 `**/.cache/*.txt`；此前忽略检查只匹配模式的最后一段，因此这些搜索会静默返回空。通
  用的未过滤搜索仍然忽略那些目录，且仓库元数据、依赖目录与在途的 `.upload-*.part` 文件保持过滤。
  ([#8408])

- **网关：** 在非 POSIX 宿主上导入携带 Artifact 的分享，不再在创建并回滚目标对话之后以 500 失败。
  `POST /shares/{token}/fork` 会在任何工作区状态存在之前回答 422，与捕获对同一受描述符约束写入者的契
  约一致。([#8402])

- **渠道：** 长篇 Discord 回复的分段不再把代码块切成两半。分段器按 Discord 客户端的方式解析围栏
  （连续三个反引号、不支持波浪线围栏、规范化 CRLF），在消息结尾处闭合代码块，并在下一条消息开头
  带语言标记重新打开；开头放不下的代码块会整体移入下一条消息，两部分都按代码渲染，而不是出现
  未闭合的围栏后跟裸 Markdown。
  ([#8384])

- **子智能体：** 此前在异步与同步两条路径上，排队等待都计入子智能体的 `timeout_seconds`，并且从
  准入到 supervisor 唤醒之间的同步工作会开启一个全新的完整超时，因此在准入后立刻阻塞循环可以
  完全逃过一秒的限制。现在执行时钟从容量槽位被授予时开始计时，包装器只等待剩余预算；任务工具的
  轮询器把排队与执行配额分开计算，并在 `polling_timed_out` 时报告实际轮询窗口，超时前重新读取
  状态，因此在最后一次休眠期间已完成的子智能体不会被取消；超过截止时间的完成会记录为超时，
  而不是发布成功。
  ([#8356])

- **运行时：** 运行前快照捕获失败时，消息 ID 边界会保持为空，而 values 模式的分块仍会重放先前
  历史，因此重放历史中残留的 `deerflow_error_fallback` 标记会把一次成功的运行翻转成 `error`。
  在没有捕获到边界时，现在由第一个 values 或 updates 帧建立重放基线，只有之后的消息 ID 才决定
  本次运行的回退；checkpoint 与调试快照会播种边界但绝不会锁定回退，没有 checkpointer 的运行
  仍把 values 帧当作当前内容。
  ([#8324])

- **技能：** `find-skills` 安装器的失败现在给出可操作的提示。在 DeerFlow 检出目录之外运行时，
  会说明安装器只能链接进 `skills/custom/`，并把沙箱或 Web 会话指向管理员的 `.skill` 导入流程；
  `npx skills add` 失败时会展示其退出状态与输出，而不是被静默吞掉。
  ([#8393])

- **运行时：** 因等待工具审批而暂停的编辑重放不再回滚。此前 finalizer 会把暂停的运行当作失败
  处理，丢弃该编辑，让恢复运行无事可做，而未应答的中断会持续阻塞该对话上的新运行；现在暂停的
  尝试仍是当前尝试，并在历史中替换源轮次。
  ([#8390])

- **网关：** 调用方可写的 `delegations` 值如果不是列表、包含非对象条目或缺少必需字段，会让状态
  合并失败并抛出未处理的 500；一旦经由 thread-state 路由被持久化，之后每一次真实的台账写入都会
  持续失败。现在台账结构会在两处调用方可写边界上以 400 校验拒绝，reducer 会丢弃无法读取的已存
  条目，因此在此校验之前写入的 checkpoint 能自愈。
  ([#8375])

- **Helm：** 只设置 `gateway.strategy.type: Recreate`（或 provisioner 的对应项）时，默认的
  `rollingUpdate` 块仍会渲染出来，而 API 服务器会拒绝它，且父 chart 无法将子 chart 的默认值
  置空——因此 ReadWriteOnce PVC 上的单个 gateway 无法切换到 Recreate。新增 `deer-flow.strategy`
  辅助模板，在 Recreate 下去掉 `rollingUpdate`；chart README 记录了 Helm 4 server-side-apply
  升级：当上一个 release 未渲染 `strategy` 时需要 `--server-side=false`。
  ([#8336])

- **MCP：** MCP 工具以 `isError` 应答且不含文本内容时，其载荷会进入模型可见的错误信息：stdio
  转换退回到把 LangChain 内容块字符串化，而 500 字符上限仍会在 ToolMessage 和 checkpoint 中
  留下 base64 前缀。现在非文本错误结果按类型与 MIME 描述并隐去载荷；错误结果中的图片或内嵌文件
  载荷为零字节时，不再在内容块转换中崩溃而掩盖服务器的诊断信息。文本错误消息与正常结果保持
  不变；sse/http 工具保留适配器的转换。
  ([#8327])

- **harness：** 循环检测现在权衡进展而不是原始调用次数。频率阈值只发出带 `action="observe_only"`
  的 INFO 指标——它们不会告警、剥离工具调用或停止运行；完全相同调用的告警与硬停止仍只作用于
  结果无进展的调用；同一路径上成功的 `write_file` 或 `str_replace` 会使更早读取的预测结果失效，
  因此先写后读的序列不再被当作重复。`write_todos` 还新增 `blocked` 与 `waiting` 状态，完成提醒
  将其视为终态，因此因外部依赖而暂停的计划不会再反复催促完成。
  ([#8248])

- **前端：** 附加项目文档时，如果浏览器封锁或填满 `sessionStorage`（在隐私受限或沙箱化的会话中对 `getItem`、`setItem` 或 `removeItem` 抛出异常），操作不再失败。
  composer 附件交接中的存储访问现在是尽力而为：写入或移除失败会保留内存中的 composer 状态，因此暂存、发送清理与 `useStagedProjectAttachments` hook 继续更新，
  而成功的附加仍会关闭选择器并导航到目标聊天。当存储的待定列表无法读取时，暂存与退役会保持其原样而不覆盖它，composer 将编辑保留在内存中；
  被封锁的区域仍可能阻止 chip 在路由变更或重新加载后保留（`docs/guide/projects.md` 记录了这些限制）。([#8347])

- **调度器：** 定时任务发往 IM 的通知不再把不带密钥词形态的凭证原样发出。URL 中的账号信息
  （`postgres://admin:hunter2@host`）以及 `Authorization`、`Cookie` 请求头的值
  （`Authorization: Bearer ...`）此前会完整进入消息；现在替换为 `[redacted]`，协议名和句子
  其余部分保持可读，不含凭证的 URL 不受影响。`Cookie` 请求头和 `Digest` 凭据会替换到行尾，
  同一行后面紧跟的文字也会一并去掉。([#8250])


- **认证：** `GET /api/v1/auth/callback/{provider}` 的提供方错误分支会在任何校验之前，把路径中的
  provider 与 `error`/`error_description` 查询参数写入日志，而这是一条公开路由，因此其中任何一个
  包含换行符都会在文本日志中伪造出第二行——即使 OIDC 已禁用。现在三者都会经过
  `sanitize_log_param`。
  ([#8355])

- **线程：** regenerate 与编辑重放路径上的扫描上限告警会把消息 id 原样写入日志，而运行输入会逐字
  保留客户端的消息 id，因此对话所有者可以在 Gateway 的文本日志中伪造一行。现在两处告警都会让 id
  经过 `sanitize_log_param`，与同函数中的其他告警一致。
  ([#8350])

- **检查点：** checkpoint 版本比较此前只比较 `channel_versions` 的值，但 LangGraph 的版本是按
  channel 划分作用域的：两个 channel 交换版本会被判为相等，因此改变状态的 checkpoint 可能被
  归类为仅含元数据的 duration 副本——在谱系中被错误挂接，并可能被保留策略清理。现在
  `channel_versions_match` 在谱系推断与所有保留路径上都逐 channel 比较。
  ([#8330])

- **运行时：** 当 finalizer 无法移除已完成运行的调度 goal 时，记录会被翻转为 `error`，但不会发布
  `error` 事件，于是流以成功收尾：web UI 不弹出运行失败提示，流式 IM 通道把该轮标记为成功，而
  记录与 `/wait` 却报告失败。现在 worker 会暂存与未持久化送达回执情形相同的终态 `RunError` 帧，
  并且只在提交的结果确实是该错误时才发布——清理期间被接受的 interrupt 或回滚仍以取消收尾。
  ([#8322])

- **线程：** `POST /api/threads/{id}/move` 不持有线程锁，因此当 DELETE 恰好落在项目写入与记录
  回读之间时，该路由会基于 `None` 构造响应——抛出未处理的 500。现在该路由返回其既有的 404
  （“Thread or project not found”）。
  ([#8318])

- **技能：** 当压缩包的成员树无法作为文件树存在——某个文件同时也是祖先目录、某个成员规范化后
  就是解压根、大小写变体或 Unicode 规范化形式的重复、或路径超出宿主限制——解压会因 `OSError`
  崩溃，或扫描预检因 `IndexError` 崩溃，安装路由返回 500 而不是校验用的 400。现在任何内容写入
  之前都会先校验每个成员，使用 NFC+casefold 的冲突键、与导出对齐的深度与分段限制，并按平台
  单位（Windows UTF-16 代码单元，遵循 `LongPathsEnabled`）做完整的目标路径检查。
  ([#8302])

- **智能体：** 单个响应中对同一工具发起足够多调用时，不再丢失整批调用。此前的逐工具频率检查会在
  任何调用执行前停止运行；现在限额内的调用会执行，只丢弃超出的部分；没有调用能落入限额的响应
  仍会停止运行，完全相同调用的硬限制仍会拒绝整批。被限流的工具在本次执行剩余期间保持阻断，靠的
  是一条会写入 checkpoint 的 `loop_cap` 状态记录，它能挺过审批暂停、恢复时的新 `run_id`、Gateway
  重启与上下文压缩；运行从第一个被丢弃的调用起报告 `loop_capped`，并在模型下一次调用时告知它
  有多少调用被跳过、多少被放行。
  ([#8267])

- **认证：** 如果某个地址在携带该 `new_email` 的 `change-password` 请求执行期间被注册，最终提交
  会撞上 `users.email` 唯一索引，客户端收到未处理的 500。现在 `update_user` 会像 `create_user`
  一样把邮箱索引冲突报告为 `ValueError`，路由将其映射到既有的 `400 email_already_exists`，
  行为没有任何变化；其他完整性错误继续向上传播。
  ([#8319])

- **网关：** regenerate 与 edit-regenerate 的准备路由读取的 checkpoint 与 threads 路由相同，但
  此前在通用处理器下构建访问器并读取最新 checkpoint，因此 delta/full checkpoint 模式不匹配会以
  裸 500 呈现，而不是指明模式翻转的 409，翻转中途的重配置则是 500 而不是 503。该映射器已移入
  共享模块（`app.gateway.checkpoint_mode_errors`），覆盖访问器构建、最新 checkpoint 读取与历史
  扫描；路由级 HTTP 错误保留其状态码与 detail。
  ([#8296])

- **存储：** 带结尾换行符的 blob kind 能通过校验：Python 的 `$` 锚点也会匹配换行符之前的位置，
  因此 `"tool\n"` 或 64 字符加 `\n`（65 字节）能到达 `local_fs` 后端的路径分段规则，尽管语法
  要求 1-64 个字符。现在 `validate_blob_kind` 用 `\Z` 锚定模式，拒绝消息会报告实际执行的匹配
  模式。
  ([#8287])

- **线程：** 状态更新携带 LangGraph 无法编译的 `as_node` 时，现在返回 422 而不是未处理的 500。
  `POST /threads/{id}/state` 会把客户端提供的名字注册为变更图的唯一节点，而 LangGraph 拒绝
  `__start__`、`__end__` 及其他保留名，以及任何包含 `:` 或 `|` 的名字——该编译失败发生在路由
  错误处理之前。现在请求模型会在构建任何图或写入任何状态之前，用相同的规则校验该名字。
  ([#8279])

- **调度器：** 迟到的启动簿记现在由认领代际（claim generation）护栏隔离。一个过期的启动认领可以
  被重新入队并被同一调度进程立即再次认领，而原尝试迟到的忙对话重新入队或启动失败只匹配状态与
  租约所有者，因此会清掉新认领的租约并释放其全局执行预算槽位——在新启动仍在进行时让另一次调度
  实例抢到槽位。现在两处释放槽位的写入还会同时匹配认领时捕获的 `attempt_count`，使过期的尝试
  成为空操作；该护栏是可选的，没有认领代际的存储库保持原有行为。
  ([#8268])

- **技能：** 图片生成技能现在先解码 Gemini base64 图片数据，再打开输出文件，因此解码失败会保留
  已有图片，而不是留下空文件或抹掉它。旧版 MiniMax `/v1/image_generation` 写入器仍在解码前打开
  目标文件——技能文档现在说明该处解码失败可能抹掉之前的图片，并建议使用新的 `--output-file`
  路径来保留原图。
  ([#8256])

- **前端：** 确认取消后台任务时，会先隔离过期读取再播种缓存。在取消应答之前发起的任务列表或详情
  读取可能在之后落地，把卡片改回“working”。现在取消操作会先精确取消列表查询与目标任务详情查询
  （`exact: true`，包括在取消进行中面板已关闭的查询），再写入已确认的状态；通过
  `fetchBackgroundTasks`/`fetchBackgroundTask` 透传 `AbortSignal`，让进行中的 HTTP 请求中止；
  并且只刷新列表，让兄弟详情加载得以保留。
  ([#7903])

- **流式传输：** 记忆流桥接器现在针对流退役或 END 隔离迟到写入。在 `cleanup` 或 END 之前捕获了
  流的生成者，之后仍可能赢得条件锁并追加事件，消耗一个序列号，并出现在已结束或已清理的流的 END
  之后；现在 `publish` 与 `publish_end` 会在锁内重新检查 `retired`/`ended` 并丢弃写入，被拒绝的
  写入不消耗序列号。恢复运行的延迟 END 重试还会在重试延迟期间重新检查流是否存在，因此不会再
  重建一个在此期间已被其他所有者清理的流。
  ([#7766])

- **能力中心：** 业务能力 HTTP 客户端此前构建在 MCP 事件循环上。`httpx.AsyncClient()` 会在构造
  函数中加载 TLS 信任库，而 `BusinessClient._request` 为内置的 dingtalk、wecom 与 HubSpot 工具
  在每次工具调用时新建一个实例，因此每条通知或 CRM 请求都会阻塞服务循环；现在构建过程经由
  `asyncio.to_thread` 执行，加了 shield 保护并始终关闭客户端。
  ([#8281])

- **网关：** `/health/ready` 的数据库探测现在与 checkpointer、流桥接器、provisioner 探测一样，
  在按类别划分的探测门后串行执行。此前它在每次请求时都从应用自己的 engine 池中取出连接，因此
  公开端点上的并发探测流量可能占住整个池（默认 15 个连接），让请求处理器等待数据库连接；现在
  未认证的探测流量每个进程最多占用一个连接。
  ([#8277])

- **tavily：** Tavily 客户端此前构建在智能体事件循环上。构造 `AsyncTavilyClient` 会在调用者的
  循环上创建其 HTTP 客户端并加载 TLS 信任库，且发生在每次 `web_search` 与 `web_fetch` 之前；
  现在构建过程在 worker 线程中运行并加了 shield 保护，即使调用被取消，也会关闭已构建完成的
  客户端。
  ([#8273])

- **调度器：** 当更新的实例已持有活跃槽位时，启动迟返回的调度实例不再报错。`reconcile_launched_run`
  此前会无条件复活已终态的行，因此在更新的实例被接纳期间，队列超时或暂停把该行推进终态会违反
  `uq_scheduled_task_run_active` 并中止启动路径，让持久运行处于未关联状态。现在终态状态、错误与
  `finished_at` 都会保留——只附加持久 `run_id`，终态结束后不回填 `started_at`——并且只有槽位
  仍空闲时才复活为 running。
  ([#8269])

- **运行时：** 未通过 artifact 交付强制的运行现在会在其流上发布失败。此前运行记录存储为 `error`，
  但流在没有 `error` 帧的情况下结束，因此 web UI 与流式 IM 通道报告该轮成功，而记录与 `/wait`
  报告失败。现在流会在 `end` 之前携带一个名为 `RunError` 的 `error` 事件并附上交付消息，与
  `/wait` 的错误信封一致；LLM 错误回退路径刻意保持无帧，因为其提示已经作为可见的助手消息流式
  输出。
  ([#8252])

- **调度器：** 当所有者的运行时事件偏好查询返回畸形响应时，定时任务的 IM 送达采取失败关闭。此前
  `None`、列表或非布尔值会跳过退出选择检查并照常发送通知，如同已启用；现在该查询会校验结构与
  取值，无效响应会把这次送达标记为可重试地搁置，且不消耗尝试次数。
  ([#7440])

- **工作区：** 输出根目录下的隐藏路径是工作状态，而不是交付物。`get_changed_output_paths` 此前
  统计每个普通文件，因此一次已完成的运行若在 `/mnt/user-data/outputs` 下留下游标/状态 JSON 或
  `.work/` 暂存目录树，交付校验会判定为不完整而失败；现在输出根目录下带点前缀段的路径会被
  排除，可见文件仍照常统计。
  ([#8254])

- **认证：** OIDC 登录现在会忽略不携带可用 `sub` 的 UserInfo 响应。此前只有在该值 truthy 时才与
  ID token 的主体比较，因此缺失、为空或非字符串 `sub` 的响应会被接受，其 `email`、
  `email_verified` 与 `name` 会替换已签名的 ID token 声明；OIDC Core 5.3.2 要求两个主体匹配后
  才能使用 UserInfo。这类响应现在会抛出 `OIDCUserInfoMismatch`，回调已将其处理为跳过 UserInfo
  请求，日志会区分省略 `sub` 的提供方与发送畸形值的提供方。
  ([#8251])

- **沙箱：** 逗号现在与其他列表分隔符一样结束主机路径掩码的尾部。命令输出中以逗号连接的主机路径
  列表会让第一个匹配项的尾部吞掉后面每个条目，这些路径因此未经掩码就到达模型——与 `:` 连接的
  `$PATH` 修复所覆盖的故障相同——而正向模式的镜像缺陷则只解析以逗号连接的虚拟路径列表中的
  第一个条目。路径内部的逗号只会缩短匹配范围。
  ([#8244])

- **网关：** 当文件条目与隐式目录冲突时，artifact ZIP 压缩包会以 409 拒绝。同时包含 `Report` 与
  `report/slides/lesson.pptx`（或同一名称的 Unicode NFC/NFD 变体）的压缩包能通过构建器的精确
  全路径检查，但在大小写不敏感的文件系统上无法解压，因为文件条目会阻止目录创建，或反之。冲突
  检测现在还会收集规范化并 casefold 后条目名称的每个隐式目录前缀，与接收顺序无关。
  ([#8232])

- **调度器：** 排在同对话活跃运行之后的排队任务运行会保持自己的 FIFO 位置，而不是一旦等待时间
  超过超时截止就变得可启动。排空查询此前会在 FIFO 检查之前移除 `created_after` 处或更早的行，
  因此某对话上若仍有更早的运行中或启动中的行，其排队实例可能乱序启动；现在运行中与启动中的行
  无论时长都会阻塞同对话的更新行，只有已过期的排队条目会被提前排除。
  ([#8231])

- **前端：** 任务表单的 Cron 预设现在要求分钟 0-59、小时 0-23、日期 1-31，
  超出范围的表达式（例如 `0 24 * * *`）会保持为自定义并保留原始文本。此前它会被识别为预设，
  在序列化以供提交时可能被限制到合法范围内的另一个时间。使用非法表达式创建或复制任务，
  或在表达式仍非法时更新调度配置，会由 Gateway 返回 `422`；仅修改其他字段不会重新校验
  未变化的调度配置。([#8020])


- **网关：** 在 TLS 代理之后，对话 URL 引用不再以 422 失败。此前只有当引用的 scheme 与 authority
  等于 Gateway 的 `request.url` 时才被接受，但没有 `FORWARDED_ALLOW_IPS` 的 uvicorn 会忽略
  nginx 的 `X-Forwarded-Proto`，因此浏览器 `https://...` 的对话链接——以及显式 `:443` 或大小写
  不同的主机名——会被拒绝。现在运行请求的 origin 按 CSRF 检查的方式解析（`Forwarded` /
  `X-Forwarded-Host` / `Host`，转发主机未带端口时再加上 `X-Forwarded-Port`），并且只比较主机与
  端口；scheme 不再比较，URL 仍是与所有者绑定的本地选择器，永远不会被抓取。
  ([#8216])

- **技能：** 数据分析技能现在能读取旧版 Excel 97–2003（`.xls`）工作簿，这是 DuckDB spatial
  读取器无法打开的格式。工作表通过可选的 `pandas`/`xlrd` 包加载，保留字面文本（`NA`、前导零
  标识符），混合类型列按文本存储；空工作表会被跳过，无法读取的工作簿会被报告而不会中断其余
  输入。`.xls` 与 CSV 分析不再安装或加载 DuckDB 的 `spatial` 扩展，因此它们在扩展缓存为空的
  情况下离线运行；只有 `.xlsx` 输入仍使用该扩展。
  ([#8215])

- **渠道：** 呈现文件的 IM 送达保持首次呈现的顺序并丢弃重复。`_extract_artifacts` 此前按从新到旧
  扫描该轮并保留每个 `present_files` 路径，因此同一轮中呈现两次的文件会被上传两次，来自不同调用
  的文件按最新调用在先的顺序到达；现在送达与 web UI 使用的 `merge_artifacts` reducer 保持一致。
  ([#8209])

- **setup：** `scripts/pnpm.py` 现在遵循 `frontend/package.json` 中固定的 pnpm 版本。此前的包装器
  会运行 `PATH` 上排在最前的全局 `pnpm`，因此 `make install` 与 `make dev` 可能用与固定版本不同
  的 pnpm 构建；现在它会读取 `packageManager`，探测已安装版本，在不匹配且 Corepack 可用时切换到
  Corepack，否则在安装前端依赖之前报告版本不匹配。
  ([#8183])

- **网关：** 延迟工具 reducer 无法合并的 `promoted` 值现在会在运行输入与线程状态边界处以 `400`
  拒绝。此前非对象记录、缺失 `catalog_hash`、非列表 `names`，或以哨兵（`{"__overwrite__": ...}`）
  或 orjson 抹除（`{"type": "__overwrite__", ...}`）拼写的 Overwrite 标记，都会在状态合并期间抛出
  异常并以 500 使运行失败；在 thread-state 路由上坏结构还会被持久化，导致该对话之后每一次
  promotion 写入都持续失败。现在 `merge_promoted` 把非对象值视为不可用且不从中携带任何内容，
  promoted channel 与其他调用方提供的 channel 一样经过同样的服务端元数据剥离。
  ([#8170])

- **网关：** 运行准入与路由范围的鉴权辅助函数不再在事件循环上读取 `get_app_config()`。此前每次
  运行启动都会内联地对 `config.yaml` 与 `extensions_config.json` 做 2 到 4 次 stat 与哈希（运行
  上下文、运行配置、模型允许列表、审批开关、对话引用），而模型列表、模型详情、技能列表、建议与
  沙箱门各自内联读取鉴权配置段。现在 `start_run` 在 worker 中构建运行上下文，并在启动的其余部分
  复用该快照——包括工具审批模式检查——因此一次运行启动只看到一份配置快照；定时分发在 worker 中
  解析递归限制，鉴权辅助函数经由 `asyncio.to_thread` 执行。
  ([#8137])

- **沙箱：** 本地 `grep` 不再匹配行终止符。能够吞掉换行符的模式（`\s$`、`[^a-z]$`、字面 `\n`）
  会匹配每一条以换行结尾的文件行，因为匹配是在带尾部 `\n` 的行上进行的，而返回的行显示为已去除
  换行的样子。现在匹配前会先去除 LF 或 CRLF 终止符，与 `grep(1)` 及远程沙箱提供方的做法一致。
  ([#8210])

- **网关：** 运行或状态更新提交的 `tool_artifacts` 条目若 `handle` 缺失、为空或不可哈希，不再破坏
  对话。registry reducer 按 `handle` 为每个条目建键，因此这种条目会在状态更新合并期间抛出异常
  （500 而不是 400），而状态路由以 `Overwrite` 持久化 reducer 的值，导致该对话之后每一次
  artifact 捕获都失败。现在两处输入边界都要求对象列表结构且带非空字符串 `handle`，并以 400
  应答；reducer 会跳过不可用的条目，使已被污染的 checkpoint 自愈。专用 registry 分支还保留
  逐条目的服务端元数据剥离，因此调用方构造的条目无法把消息元数据持久化进被 checkpoint 的
  registry。
  ([#8207])

- **网页抓取：** 来自 `.env.example` 的占位密钥不再发送给搜索与抓取提供方。`make config`/
  `make setup` 会把 `JINA_API_KEY=your-jina-api-key` 这类模板值复制进 `.env`，而默认无密钥的
  Jina Reader 会把该文本当作 Bearer 密钥转发，因此全新安装的每次 `web_fetch` 都以 401 失败，
  而 `make doctor` 却报告网页抓取已配置。现在九行模板已注释掉；`provider_credentials.resolve_api_key`
  只把随附的 `your-...-key/-token/-secret` 值视为未设置（操作者自己的 `your-...` token 仍会发送）；
  Serper、Serply、Sofya、SpecStream、Unbrowse、Webz、Brave、Tencent WSA 与 You.com 都通过同一
  规则解析密钥；`make doctor` 镜像每个提供方的密钥优先级——包括权威的 Browserless token 字段，
  以及一个在没有密钥时不再报告 ok 的 GroundRoute 条目。
  ([#8206])

- **调度器：** 队列超时扫描或队列排空中的单条记录出现异常时，调度器会记录该失败并继续处理剩余队列，以及同一轮启动的到期任务。过期记录会在所有者排名和批次限额之前被排除，启动领取还会再次检查同一截止时间，因此超时清理失败时遗留的排队记录既不会启动，也不会挤占正常排队工作的候选位置，只会继续等待超时恢复流程处理。([#8047])

- **GitHub：** 铸造 GitHub App 安装令牌时，不再在通道管理器的事件循环上构建 App JWT。此前每次
  冷启动或临期令牌都会在 `jwt.encode` 内部解析并校验 RSA 密钥（约 50 ms 停顿中的约 45 ms，且期间
  持有 GIL）；现在只要 PEM 文本未变化就会复用已解析的密钥——每次铸造仍会重新读取，因此轮换无需
  重启，解析失败也永不缓存——而 JWT 改在 `asyncio.to_thread` 中构建，把后续铸造的事件循环停顿从
  约 48 ms 降到约 1.4 ms。
  ([#8203])

- **记忆：** 提取器响应中某个分节返回非字符串摘要（列表、对象、数字、布尔或 null）时，不再破坏
  已存储的记忆。此类值此前能通过旧的真值检查并覆盖该分节的摘要；DeerMem 现在要求非空字符串，
  跳过该分节并保留现有摘要，同一批次中合法的兄弟分节和新事实仍会正常提交。
  ([#8192])

- **子智能体：** `task_tool` 和 `batch_task_tool` 不再在各自的异步工具体内同步读取子智能体注册表。
  此前每次读取在 1 秒 TTL 未命中时都会扫描受管定义存储以获取缓存签名——文件存储会对定义目录执行
  glob 和 stat，SQL 存储执行逐行查询——而沙箱策略检查可能读取配置文件，从而拖慢每一次并发运行的
  流式事件循环；这些步骤现在与同一工具中的其他阻塞解析一样，改经 `run_assembly` 分发。
  ([#8189])

- **调度器：** 存储的 `schedule_spec` 格式损坏（null、列表、数字）的定时任务，现在可以通过编辑
  API 修复，不再卡死。此前校验会在该存储形态上崩溃，编辑和恢复都无法触碰该任务；这类 spec 现在
  在编辑和恢复时会以 `422 invalid_schedule` 拒绝，而提供合法的 `schedule_spec`（例如对已暂停的
  间隔任务提供 `{"every_seconds": 900}`）会替换损坏的存储值。
  ([#8188])

- **doctor：** `make doctor` 不再把占位符或仅含空白字符的模型凭证报告为已配置。从 `.env.example`
  复制来的 `your-...`、`replace-with-...` 之类的值，以及去除空白后为空的值，此前都能通过每个模型
  环境变量的"已设置"检查，导致全新安装看似就绪而所有模型调用都认证失败；这些值现在会失败并提示
  "Set {var} to a real key in your .env file"。
  ([#8184])

- **受管子智能体：** 受管子智能体的更新即使发生在同一个时钟刻度内，也会改变注册表签名。对端注册表
  以 `(id, updated_at)` 作为快照键，但 Windows 上墙钟的分辨率约为 15.6 ms，且可能落后于时钟有偏差
  的对端的时间戳，因此更新可能让 `updated_at` 保持不变，对端也就永远不会使快照失效。
  `SqlManagedSubagentStore.update()` 现在在读取时间戳前先序列化写入者（SQLite 上用
  `BEGIN IMMEDIATE`，Postgres 上用 `FOR UPDATE`），把 SQLite 的 naive datetime 归一化为 UTC，
  并在时钟未前进超过原时间戳时将其加 1 微秒。
  ([#8076])

- **网关：** 创建对话时在元数据中带上 `step`、`parents`、`counters_since_delta_snapshot`
  等由检查点自身维护的键，不再让该对话损坏。此前这些键会写入对话的首个检查点，错误的 `parents`
  会让该对话的历史记录永久返回 500，错误的 `step` 或增量计数器会让之后每一轮对话都失败；
  `deerflow_agent_name` 还会被当作服务端写入的值复制到下一次状态更新中。现在首个检查点不再从
  请求中接收这些键。([#8019])


- **MCP：** 两个已启用的 MCP 服务器可能绑定同一个工具名（服务器 `a` 暴露 `b_x`、服务器 `a_b`
  暴露 `x` 时，二者都绑定 `a_b_x`）。两份声明都会到达模型，而提供方只静默保留其中一个。现在
  重复的绑定名会被丢弃并给出警告，按启用服务器的声明顺序指明保留的服务器。注意，只有当胜出
  服务器的发现持续成功时，保留结果才是稳定的：如果胜出者的发现暂时失败，靠后的重复项会重新
  生效，因此同一绑定名背后的实现在不同缓存代际间可能随服务器健康状况而交替。
  ([#8135])
  

- **通道：** 企业微信不再丢弃 2–10 MB 的图片。此前适配器把图片上限定为 2 MB（同一协议中语音的限制），
  超出即在上传前被跳过，消息到达时缺少图片。现在图片上限与平台的 10 MB 对齐；普通文件 20 MB 的限制不变。([#8174])


- **沙箱：** 当 Bash 命令可能仍在运行且其会话无法关闭时，AIO 沙箱会被回收，防止热复用后出现
  迟到的写入。已确认终止的命令仍可复用。([#8104])

- **线程：** 在 Windows 上删除对话时，若工作区中存在路径超过 `MAX_PATH` 的文件，不再失败并报
  `Failed to delete local thread data.`。现在会在删除前通过 Windows 扩展长度命名空间解析线程目录。
  ([#8144])


- **通道：** WeCom 群聊中 `@机器人 /new` 这类带提及的命令现在按命令执行。WeCom 会把提及保留在
  正文里，而命令识别要求裸的前导 `/`，于是群里的 `/new`、`/status` 被当成聊天轮次。现在仅在命令
  识别时跳过前导提及；普通聊天保留提及，`/connect` 行为不变。与飞书、钉钉的处理一致。([#8118])


- **子智能体：** 即使全局授权处于关闭状态，工具允许/拒绝列表也会作用于中间件声明的工具，
  包括对 `task` 的默认拒绝。受限子智能体会显式拒绝非 Sequence 声明，无效声明会给出中间件
  专属的配置指引。最终图组装会同时检查显式工具与中间件工具；框架生成的发现辅助工具保留其
  过滤后的目录。([#8136])
  

- **子智能体：** `read_batch_item` 会校验返回的行确实处于请求的位置，而不再信任
  `list_items(offset=position)`。当持久化条目行存在空洞时（例如保留策略删除之后），基于 OFFSET 的
  分页会跳过幸存的行，把下一条目的报告挂到被请求条目的键下，工具层也会从错误的基准推算
  `next_position`；跨过空洞的读取现在返回 `not_found`，与早已校验位置的 `read_browser_batch_item`
  一致，负数位置也以同样方式拒绝。
  ([#8191])

- **飞书：** 飞书帖子消息（桌面客户端的富文本格式）中附加的文件不再被丢弃。此前只匹配帖子正文中的
  内联 `[image]`/`[file]` 占位符，位于帖子顶层 `files` 数组中的附件永远到不了智能体；现在这些附件
  的 `[file]` 占位符会追加在解析后的正文之后，并从末尾开始填充，因此用户手打的字面 `[file]` 不会
  吞掉附件路径。`/goal` 这类命令会在参数解析之后收到附件占位符，而格式错误的 `files` 数组也不会
  丢失消息文本。
  ([#8190])

- **子智能体：** 被调整（Steer）的子智能体的最终报告现在能保留到父级的上下文快照中。Steer 会在
  子智能体结束前释放父级的回合，`wait_tool` 因此返回待定占位符，真实报告随后以隐藏的子智能体结果
  消息到达，而 `ParentContextSnapshot` 此前会丢弃这条消息；后续 `context_mode=snapshot` 的委派
  因此继承了待定结果，无法使用父级已收到的引用内容。隐藏的结果消息现在会作为历史对话数据保留。
  ([#8167])

- **Helm：** 网关的 `init-home` 和 `init-extensions` 容器现在可通过 `gateway.initContainers.image`
  （默认 `busybox:1.36`）和 `gateway.initContainers.resources` 配置镜像与资源。此前两个镜像都是
  硬编码且未设置资源，只从镜像源拉取的集群无法启动网关，命名空间针对 `limits.*` 的 ResourceQuota
  也会拒绝该 Pod。
  ([#8161])

- **记忆：** 导入包含两条相同 fact id 条目的记忆备份时，现在无论条目顺序如何都会被拒绝。此前的
  重复检查依赖已准备写入的映射，而该映射会跳过归一化内容与已存事实相同的条目，因此"未变化条目 +
  已编辑重复条目"的顺序会被接受，反之则报错——并且容量选择可能在存储守卫运行之前就丢弃两个同 id
  副本之一。现在所有传入 id 都在归一化之后、容量选择之前校验，守卫同时覆盖 apply-changes 与基础
  `save()` 两条路径，`POST /api/memory/import` 返回的 `400` detail 会指出重复的 id，而不是泛泛的
  facts 数组消息。
  ([#8153])

- **客户端：** 具名 `DeerFlowClient` 上的记忆管理现在作用于该智能体自己的 bucket。此前这些管理方法
  会省略 `agent_name`，`create_memory_fact` 把事实写进用户的默认 bucket，而智能体注入的上下文却
  来自它自己的 bucket——事实持久化了，但同一个客户端永远召回不到。`agent_name` 现在会传给
  `get_memory`、`export_memory`、`import_memory`、`reload_memory`、`clear_memory` 以及单条事实的
  CRUD 调用；不支持按智能体划分的后端现在会抛出其不支持操作的错误，而不是静默地按默认 bucket
  应答。
  ([#8146])

- **子智能体：** `task` 工具的继承模型回退不再在异步工具体内同步解析 `get_app_config()`。缓存未
  命中时会从磁盘读取配置和扩展文件，从而拖慢每一次并发运行的流式事件循环；该解析现在与工具的
  其他配置读取一样，改经 `run_assembly` 分发。
  ([#8134])

- **智能体：** 当提供方在多个响应间复用工具调用 id，或 `task` 委派等待人工审批时，委派台账仍保持
  精确。此前把每个响应的调用从 `call_0` 开始编号的提供方会覆盖更早委派的描述，在其仍在运行时就
  取走其结果，并把 `subagents.max_total_per_run` 上限冻结在同一个 id 上，让一次运行可以一次响应
  一个地启动任意数量的子智能体；现在每个条目通过 `pair_tool_call_results` 记录发起委派的 AIMessage
  与结果对，后续响应中的同一 id 会成为一条独立委派。当 `task` 位于 `hitl_approval.tools` 中时，
  恢复运行的捕获窗口从既有消息之后开始，看不到发起委派的 AIMessage，条目便永远停在无结果的
  `in_progress`；恢复后的窗口现在会结清发起运行的条目，被拒绝或否决的 `task` 以 cancelled 结清。
  已停止运行的悬空委派由其自身的响应关闭，不再因更早的 `call_0` 回复而停留在 `in_progress`；在
  委派 id 出现之前写入的台账条目会被认领，而不是被重复计数。
  ([#8128])

- **前端：** 侧边栏对话菜单中的 **分享** 现在复制指向当前部署的链接。此前在 `localhost` 和
  `127.0.0.1`（`make dev` 与 Docker 的默认地址）上，复制的是托管演示站
  （`deer-flow-v2.vercel.app`）的链接：该链接无法打开对话，打开时还会把线程 ID 发送到外部主机。
  ([#8126])


- **脚本：** `python scripts/check.py --help` 和 `python scripts/setup_wizard.py --help` 现在会在
  执行任何工作之前打印用法并以 0 退出。此前两个入口都完全忽略自己的参数：`check.py` 的 `--help`
  会运行完整的依赖探测（在缺少工具的主机上以 1 退出），而 `setup_wizard.py` 的 `--help` 会进入
  向导，并可能在已有检出上重写 `config.yaml` 和 `.env`；未知标志此前被静默忽略，现在以 2 退出并报
  "unrecognized arguments"。无参数的 `make check` 和 `make setup` 调用不受影响。
  ([#8152])

- **Helm：** nginx Deployment 现在会像前端、网关、Provisioner、Postgres 与 Redis 工作负载一样应用
  `deer-flow.imagePullSecrets`。当 `nginx.image` 指向私有镜像仓库时，nginx Pod 此前会一直停留在
  `ImagePullBackOff`，而其他 Pod 都能正常启动。
  ([#8123])

- **Docker：** `scripts/sandbox-mode.sh` 现在能识别 `sandbox:` 行内 YAML 注释，在精确匹配 provider
  之前先从 `use:` 值中剥离注释和引号，并忽略嵌套的 `provisioner_url` 键。`sandbox:  # aio` 这样的
  行此前会让脚本无论配置了哪个 provider 都报告 `local`，被截断或带后缀的 provider 值也可能被子串
  匹配命中。
  ([#8103])

- **Telegram：** 被 Telegram 拒收的照片会以文档形式投递。照片上传因 `PHOTO_INVALID_DIMENSIONS` 或
  `IMAGE_PROCESS_FAILED` 失败时此前会直接丢弃附件；现在会用相同字节、文件名和回复目标经
  `send_document` 重试一次。其他 `BadRequest` 错误和取消行为不变。
  ([#8056])

- **社区工具：** Browserless 现在会拒绝 httpx 无法使用的超时值。配置 `timeout_s` 为 `0` 或负数时，
  面对健康后端的每次抓取和截图都会以 `ConnectTimeout` 失败；`nan` 会抛出
  `ValueError: deadline must not be NaN`；`inf` 会让请求没有截止时间而永远无法完成——每一种都在
  静默地让该 provider 失效。非正数、非有限值和无法解析的值现在会回退到文档中的 30 秒默认值并给出
  警告；正的有限值保留且不设上限。
  ([#8025])

- **运行时：** 多 Worker 模式（`run_ownership.heartbeat_enabled`）下，已被其他 Worker
  接管的运行不再被原 Worker 恢复。此前装配证据通过无条件的整行 upsert 写入，在对端接管后会把
  行改回 `running` 并清除接管错误；运行可能在对端已报告失败后以 `success` 结束，或被再次接管。
  现在仅当该 Worker 仍持有活跃运行的有效租约时，才将证据合并到行元数据
  （`RunStore.merge_owned_metadata()`），否则在执行前停止该运行。启用心跳的自定义
  `RunStore` 实现必须实现该方法。([#8046])


- **子智能体：** 在共享文件存储中并发创建同名受管子智能体时，现在会保留胜出的定义并向落败的
  请求返回 HTTP 409，而不是报告两次成功并覆盖其中一个定义。Gateway 启动时还会探测硬链接支持，
  并在存储卷无法支持受管子智能体创建时给出警告。([#8132])


- **智能体：** 启用 `hitl_approval` 时，缺少可用 id 的高风险工具调用不再卡死对话。此前提供方
  省略工具调用 id（`None`）或在同一响应内重复同一 id 时，中间件会带着 Gateway 永远无法校验的
  审批载荷暂停：每次恢复都以 422 失败，每次新运行（包括全部拒绝）都被 409 拦截。空 id 在技术上
  本可恢复，但现在同样会被拒绝，因为严格的提供方在重放对话时会拒绝空 id。这类调用现在会从模型
  响应中移除并附上一条可见的拒绝说明，而不是进入暂停；各拒绝路径也不再为 null id 构造无效的
  `ToolMessage`。与普通调用共用 id 的调用会在可被按结果应答之前先被剥离，因此下一个请求不会用
  两个结果声明同一个 id。对于工具调用 ID 为 null、空白或重复的已存储 v1 暂停（[#8071]），
  线程属主可以拒绝所有受影响的调用并继续对话，但无法批准这些调用。审批卡片会列出受影响的工具。
  选择 **Reject all and finish** 后，客户端会按原顺序发送原始 ID。Gateway 仅在暂停记录唯一匹配且
  拒绝的调用 ID 和顺序与记录完全一致时接受请求，随后丢弃这些调用，不执行它们。即使该次运行已标记为
  已应答，线程属主仍可通过这种方式恢复对话，后续对话遵循当前审批策略。([#8069], [#9987])


- **运行时：** HITL 拒绝现在会随恢复运行写入对话的消息历史，而不是只存在于检查点状态中——
  包括审批被关闭后的“全部拒绝”逃生路径，以及暂停期间受控工具发生变化时的同一路径。([#8073])


- **摘要：** vLLM 压缩在检查触发条件与估算应保留的历史量时，会计入回放给模型的推理 token。
  DeepSeek、MiMo、MiniMax 与 StepFun 适配器现在在检查触发条件与估算保留量时以同样的方式计入其回放的
  `reasoning_content`（vLLM 的 `reasoning` 字段在存在时仍优先，LangChain v1 reasoning 块被排除，
  因为 Chat Completions 会在回放之前丢弃它，Responses-API 绑定不增加回放成本），因此一段其隐藏推理把它推
  过触发线的历史——653 个计数令牌此前被读作 28——会被压缩，而不是悄悄超出预算。([#8077], [#9679])
  

- **网关：** 同一用户对同一次运行重复提交反馈时，现在返回 409 而不是 500。
  `POST /api/threads/{id}/runs/{run_id}/feedback` 每个用户每次运行只允许一条反馈；此前重试，
  或对同一次运行的另一条消息提交反馈，会触发该唯一约束，Gateway 因未处理的数据库错误而失败。
  409 会提示调用方改用同一路由的 `PUT` 更新已有反馈。([#8064])


- **前端：** 重新打开对话时，会在 Artifact 侧边栏恢复已成功交接的共享产物。([#8080])


- **沙箱：** 来自相互独立的子智能体的 AIO 命令在携带按调用配置的环境变量时，现在会并发执行，
  包括 Lark CLI 命令。同一子智能体内的命令仍保持先后顺序，客户端清理时会将其排空。


- **沙箱：** 启动时恢复的 BoxLite VM 现在在提供方的事件循环上执行健康检查、命令与清理，
  避免同步/异步 SDK 不匹配使恢复成功的健康 VM 在第一条命令上失败。([#8072])


- **上传：** 重新上传文件名与复合归档后缀冲突的文件时，去重计数器不再插入后缀内部。
  第二个 `report.tar.gz` 现在命名为 `report_1.tar.gz`（与 `report_1.tar`、`report_1.txt` 一致），
  而不是 `report.tar_1.gz`，文件类型检测所需的扩展名得以保持完整。([#8042])


- **网关：** 调用方传入的 `skill_context` 条目若不是对象、或没有可用的 `path`，不再在状态合并时
  （`merge_skill_context` 会索引 `entry["path"]`）以 500 使运行失败。这两种形态现在都在运行输入和
  对话状态边界处以 `400` 拒绝，与 todos 和 delegations 通道保持一致，且每个条目的 `name` 会归一化
  为字符串。
  ([#8091])

- **钉钉：** 钉钉文件发送现在会校验收件人状态。P2P 批量发送 API 即使在唯一收件人被拒
  （`invalidStaffIdList`）或被限流（`flowControlledStaffIdList`）时也返回 HTTP 200 和
  `processQueryKey`，于是 `send_file` 报告成功而文件从未送达。缺少 `processQueryKey`、或目标出现
  在任一列表中，现在都会把该次发送报告为未送达（群发不受收件人列表约束）；列表中的其他用户不影响
  目标。
  ([#8089])

- **记忆：** DeerMem 在运行性启动失败时会保留检索索引。`create_fts5_retrieval` 此前对任何
  `sqlite3.DatabaseError` 都重建索引，忙碌、锁定、只读或 I/O 失败的索引会在启动时被删除并从头
  重建。现在只有 SQLite 的 `SQLITE_CORRUPT` / `SQLITE_NOTADB` 错误码（非数据库文件，或
  `:memory:`）才重建索引；其他失败会回退到子串搜索，现有索引保持完好。
  ([#8084])

- **智能体：** ToolProgress 会在多次图入口之间隔离迟到的进度评估。在新图调用（包括同一次运行内的
  目标续跑）之前捕获的工具结果或排队提示，此前仍可能在新入口重置跟踪之后推进过时的阶段状态或恢复
  过期的进度提示。现在结果和待定提示都携带捕获时所处入口的 epoch，一旦更新的调用开始即被丢弃。
  ([#8083])

- **智能体：** InputSanitization 在重建用户内容时也会丢弃空的 typed 文本块
  （`{"type": "text", "text": ""}`）。上一次修复移除了空的裸字符串，却会把空 typed 块原样重新
  发出，而严格的 Chat Completions 端点和 Anthropic 都会拒绝它们——并让之后每次重发该消息的模型
  调用持续被拒。空条目在开头、中间和结尾位置都会消失；仅由空条目组成的列表会折叠为一个空 typed
  块，仅含空白的分节仍能让该轮存活。
  ([#8066])

- **记忆：** 不安装可选的 `memory-zh` extra 也能召回 CJK 子短语。未安装 jieba 时 `_tokenize` 会
  回退到按空白切分，FTS5 索引因此把整段中文串当作单个 token，所有 CJK 子短语查询都查不到结果，
  而相关性排序器对同样的文本早已输出字符二元组。现在索引和查询共用排序器的 CJK 二元组切分，单字
  查询会转成 FTS5 前缀短语（`"重"*`）以匹配以其开头的 token。升级后的首次搜索会重建现有索引行。
  ([#8022])

- **网关：** 删除线程时不再在对话仍可读取的情况下返回成功。此前
  `DELETE /api/threads/{id}` 在检查点存储失败时只记录 DEBUG 日志，仍删除线程元数据行并
  返回成功；之后任何已登录用户都能通过 `GET /threads/{id}`、`/state`、`/history` 和
  `/goal` 读取残留的标题和消息，所有者也无法重试。现在删除会返回 500 并保留线程，所有者
  可以再次删除。([#7992])


- **网关：** 使用已被其他用户占用的调用方指定 `thread_id` 创建对话时，现在返回不泄露信息的
  404（`Thread not found`），而不是 500。重复键恢复路径回读现存行时会绕过所有者范围，使跨
  所有者的情形与 `ThreadOwnershipConflictError` 的处理一致；没有现存行的重复键仍以 500 报告。([#8057])


- **模型：** 取消使用 Codex 的任务时，会关闭上游 HTTP/SSE 连接，包括等待响应头期间；
  重试等待也可取消。本地资源会释放，远端服务仍可能继续生成。([#8053])


- **前端：** 对话流式过程中的服务端错误会显示可操作的 toast。5xx 失败此前会把原始的序列化错误
  对象直接抛给用户；500–599 状态现在会显示 `The service is temporarily unavailable (HTTP <status>).
  Please try again.`（同时提供 zh-CN 本地化文案），并把原始消息记录到控制台以便诊断。审批相关的
  错误文案不变。
  ([#8041])

- **智能体：** InputSanitization 会在其与文本相关的提前返回之前，从真实的用户内容列表中移除空的
  裸字符串，因此仅含图片或已被框架包裹的请求不再携带会被严格 Chat Completions 端点拒绝的裸 `""`
  内容分节；仅由空字符串组成的列表会变为空字符串。请求副本保留消息元数据，持久化的历史不受影响；
  空 typed 文本块不在本次变更范围内。
  ([#8038])

- **线程：** 删除对话会同时把该对话的运行从提供服务网关的内存中清除。`RunManager` 的 `get()` 和
  `list_by_thread()` 从一个进程本地注册表应答，而删除路径此前从不触碰它，因此
  `DELETE /api/threads/{id}` 返回 200、对话本身已 404 之后，`GET /api/threads/{id}/runs` 仍会列出
  该运行，单运行端点也会以 `kwargs` 中带原始提示词的形式继续返回 200，直到下次重启。删除路径现在
  会调用 `RunManager.discard_thread_runs()`；在收尾途中被捕获的记录会被打标、对所有读取路径隐藏，
  并在其尾部完成时清除。
  ([#8036])

- **技能：** 对 URL userinfo 槽位中带方括号的字面量，SkillScan 在所有 Python 版本上都判定为无
  主机。`_http_host` 依据 `urlsplit(url).hostname` 应答，而它对歧义 authority
  `http://[::1]@Example.COM/api` 的判定因解释器而异——3.12 把方括号当作 userinfo 并返回
  `example.com`，3.13 拒绝该 authority 并返回 None——导致 URL 在外传检查中被算作本地还是出站随
  运行时漂移。现在会在读取 `hostname` 之前拒绝 userinfo 中的裸方括号，沿用其他 authority 形态对
  畸形 URL 的处理：无主机，因此按出站对待。
  ([#8017])

- **子智能体：** 当提供方复用工具调用 id 时，`tests_passed` 证据仍按调用各自保留。id 只在单个响应
  内唯一，而非整段对话唯一，因此两个回合都可能发出 `call_0`：bash 证据映射此前会用最后一次调用的
  命令标注复用 id 下的每个结果——一次通过的子集运行（`pytest tests/unit`）变成了完整套件的
  证据——按工具调用 id 合并分块还让过期的通过覆盖最新的失败并占据叶子。现在结果经
  `pair_tool_call_results` 配对，它只从调用自己所属的响应中应答；每次运行在执行顺序中仍是独立
  条目，无 id 的调用不记录证据。
  ([#8012])

- **网关：** 可重试的对话输入会排在终态回执之前。`list_thread_inputs` 此前不论状态都保留最新的
  32 条条目，两批 `applied`/`cancelled` 回执会掩盖更早的 `pending` 输入，使其永远无法重新提交。
  未决输入（pending / not_applied）现在排在最前，各组内按最新优先，上限 32 条并恢复为时间顺序；
  当未决输入超过 32 条时，响应会有意不返回任何回执。
  ([#8008])

- **记忆：** FTS5 记忆搜索会在套用请求的结果数量之前，从全部匹配中选出综合得分最高者。此前查询仅
  按 BM25 取 `top_k * 2` 行，再在该子集上用 BM25、时间衰减与置信度的综合分数重排，于是关键词密度
  较低但综合得分最高的事实——一条冗长、高置信度且较新的偏好——在请求较少结果时会在打分之前就被
  裁掉。现在用一个流式堆限制保留行数，调试日志会报告匹配数与保留数。
  ([#8005])

- **调度器：** 存储的调度格式损坏不再中断调度器轮询。`schedule_spec` 因运维编辑或旧版本发布而遗留
  为 JSON null、列表或字符串时，会在 `stored_next_run_at` 中从 `.get` 抛出 `AttributeError`——它
  此前只捕获时区丢失或更新版 cron 解析器的值错误——而启动失败处理器会重新计算调度，错误因此每一轮
  都逃出 `run_once` 的已认领任务循环。这类任务现在会与其他不可用调度一样被暂停并记录原因，单个
  任务的分发失败也不再中断其认领批次中的其余任务。
  ([#7998], [#7999])

- **Artifact：** Artifact 的范围响应校验与流式传输的是同一个文件代际。ETag 此前由一次 `stat()` 和
  单独打开的句柄计算，若沙箱同步在两者之间原子地替换了同尺寸文件，续传下载就可能拿到来自一个
  代际的校验器和另一个代际的字节；`_ArtifactFileResponse` 现在只打开句柄一次并对其执行 `fstat`，
  ETag、缓存的 SHA-256 与每个响应字节都来自这个固定的描述符。在 Windows 上，选中的区间会先复制
  到私有临时文件，公共句柄在发送响应头之前关闭，使 Artifact 的链接数保持不变，以通过 ZIP 单链接
  检查。
  ([#7978])

- **技能：** 不是有效 UTF-8 的技能状态会被当作缺失读取，而不再抛错。`_read_manifest` 和
  `_read_skill_states` 捕获 `OSError` 和 `JSONDecodeError`，但 `UnicodeDecodeError` 属于
  `ValueError`，两者都匹配不上，于是无法解码的 projection 清单或用户画像状态会让读取崩溃，而不是
  退化为"无清单"/"无覆盖"。解码失败现在走同样的 fail-open 路径并记录异常；由无法读取的清单触发
  的重建以 debug 级别记录。
  ([#7963])

- **任务接续：** 归档搜索按去重后的来源计数。FTS 查询此前在去重之前就应用 SQL `LIMIT`，一个被
  多次归档的来源——同一来源可能以不同长度存储——可能占据多个排名行，把其他来源挤出八条结果的
  预算；查询现在会对有界归档内的全部匹配排名，并在选出八个不同来源 id 后停止，保持 FTS 顺序。
  ([#7956])

- **社区工具：** SearXNG 与 Jina 客户端现在通过 `asyncio.to_thread` 构建 `httpx.AsyncClient`，
  为社区搜索 provider 在事件循环之外完成 TLS 设置。构造函数中的同步信任库读取此前运行在事件循环
  上；请求和清理仍留在循环上，Jina 不准入时的爬取路径也遵循同样规则。
  ([#7933])

- **typesafe：** `TypeSafeClient.aask` 通过 `asyncio.to_thread` 构建每次评估使用的
  `httpx.AsyncClient`。构造函数同步加载证书库，而 `aask` 是 `GuardrailMiddleware.awrap_tool_call`
  等待的路径加上两条记忆路径，因此每次受护栏保护的工具调用都会为读取信任库而卡住网关循环；请求
  和清理仍留在循环上，在取消期间构建的客户端会被关闭。
  ([#7931])

- **沙箱：** 来自独立子智能体的 AIO 命令在携带按调用环境变量时（包括 Lark CLI 命令）现在可以并发
  运行。同一子智能体内的命令保持有序，客户端清理会将其排空。携带环境变量的调用共享每个沙箱的
  Bash 准入上限 `sandbox.environment.AIO_BASH_MAX_SESSIONS`（正整数，默认 `50`），与
  `MAX_SHELL_SESSIONS` 相互独立；超出的调用在等待时不创建会话，等待期间可以取消。
  ([#7841])

- **中间件：** 启用 PII 脱敏时，不含空格的长文本（例如粘贴的十六进制转储）不再让 Gateway
  卡住。此前邮箱检测器的耗时与这类文本长度呈平方关系，而脱敏会在每次模型调用时重新扫描全部
  用户消息，因此一次 100 KB 的粘贴会让每次模型调用阻塞所有线程约 6 秒。现在扫描为线性耗时，
  且脱敏的地址与此前完全相同。([#8006])


- **智能体：** 即使模型提供方复用消息 ID，Token 预算也会分别统计已接受的模型调用，
  避免重复 ID 绕过配置的上限；触发硬停止时保留已完成的结构化输出工具结果。
  ([#8050])


- **子智能体：** 受管子智能体创建现在会在共享的 `normalize_managed_subagent_name(..., for_creation=True)`
  校验器与 Gateway `/api/subagents` 边界拒绝 Windows 保留设备名（`CON`、`PRN`、`AUX`、`NUL`、
  `COM1-9`、`LPT1-9`），在尝试文件系统写入之前先行拦截，避免 Windows 主机上的 `OSError` 失败；
  既有的读取与删除操作保持宽松。


- **调度器：** 一个已保存的计划无法再计算的定时任务，不再让其他所有任务停止运行。此前
  已保存的时区或 cron 表达式失效时（例如升级后时区数据库中缺少该时区，或新版 croniter
  不再接受该表达式），在调度器轮询中计算其下一次运行时间会抛出异常；其启动租约过期后，
  之后每次轮询都会在接纳到期任务之前失败。现在该任务会被暂停，并把原因记录为最近错误；
  在修复计划之前，恢复该任务会提示具体问题。([#7993])


- **模型：** 使用 Claude Code OAuth token 的 Claude 模型，不再在请求带有 `betas` 时每次
  都失败。此前 OAuth 所需的 beta（`oauth-2025-04-20` 等）只放在客户端默认的
  `anthropic-beta` 请求头里，而 SDK 会用请求自身的 `betas` 替换这个请求头；因此只要配置了
  `betas`（即使是 `[]`）、调用时传入 `betas`，或使用了 langchain-anthropic 会为其追加 beta
  的服务端工具，OAuth beta 就会丢失，Anthropic 随即拒绝该 token。现在 OAuth beta 会排在
  请求 `betas` 以及 `extra_headers` 中 `anthropic-beta` 的最前面。
  ([#8061])


- **社区工具：** 以换行结尾的搜索或抓取 API 密钥不再泄露到对话中。GroundRoute
  （`GROUNDROUTE_API_KEY`）、InfoQuest、Tavily、Exa、Jina、Firecrawl、fastCRW 和
  Crawl4AI 此前把读取到的密钥原样写入 HTTP 请求头；从文件读取的密钥（例如用
  `--from-file` 创建的 Kubernetes Secret）会让传输层报出 `Illegal header value
  b'Bearer <key>\n'`，这条包含完整密钥的消息成为模型和对话历史保存的工具结果，
  其中四个提供方还会把它写入日志。现在这些密钥与其他提供方一样经过
  `provider_credentials.resolve_api_key` 处理；Tavily、Exa、Firecrawl 和 fastCRW
  的配置密钥为空时会回退到环境变量。fastCRW 没有自己的密钥时，不再让 Firecrawl SDK
  把 `FIRECRAWL_API_KEY` 发送到 fastCRW 端点；`TAVILY_API_KEY`、`EXA_API_KEY` 或
  `FIRECRAWL_API_KEY` 只含空白时按未设置处理，不再原样交给 SDK。([#7981])
  

- **社区工具：** Browserless 是最后一个直接读取原始 token 的搜索/抓取提供方。从文件读取的
  `BROWSERLESS_TOKEN` 或配置 `token` 会保留尾部换行，并被原样用作鉴权查询参数，导致
  `web_fetch` 和 `web_capture` 在密钥本身正确时也全部鉴权失败。现在两者都经过
  `provider_credentials.resolve_api_key` 处理，且只有省略 `token` 键时才回退到环境变量：
  显式配置 `""` 或 `null` 仍可让自建 capture 端点跳过鉴权。([#8043])
  

- **智能体：** 提供方停止之后，Goal 续跑回合仍会显示 Todo 提醒。只要 `runtime.context` 携带
  `safety_capped` 或 `model_length_capped`，`TodoMiddleware` 就会抑制完成提醒，但 worker 会在
  运行隐藏的 Goal 续跑回合间保留该键，而未达成的 Goal 会在这些提供方停止之后继续，因此一次被截断
  的响应之后，后续每一轮都丢失提醒，并可能带着未完成条目停止。提供方安全与长度停止现在只作用于
  它们所结束的那次响应，通过其上标注的 `safety_termination` / `model_length_termination` 标记
  识别；运行级的循环与 token 停止仍读取上下文。
  ([#8004])

- **智能体：** 结束交替工具循环的成功结果会原样送达模型。`OSCILLATION DETECTED` 检查此前只统计
  最近四次调用中的三次失败，而不检查当前这次，因此在两个工具接连失败之后，成功的调用会被附上
  警告——恰好在循环结束时破坏 JSON 这类结构化输出——而包含一次成功的窗口也可能在下一次失败时
  告警。现在只有窗口内全部调用都失败才告警；交替失败仍会报告。
  ([#8001])

- **Telegram：** 最终回复的发送会等过 Telegram 的洪泛窗口。`sendMessage` 或 `sendRichMessage`
  遇到 429 时，此前只按朴素的 `2**attempt` 退避休眠，在服务器的 `retry_after` 到期前就丢掉了
  回复。重试延迟现在取该退避与服务器提示中较长者，每次重试上限 60 秒；其他渠道保持共享退避，
  "Working on it..." 确认消息仍为尽力而为。
  ([#7990])

- **记忆：** 没有文本的回合不再进入记忆更新提示。无内容的消息此前渲染为字面 `None`，不含文本块的
  块列表则渲染为 Python repr，包括仅含图片回合的 base64 `data:` URL，提取提示因此读到一行伪造的
  `Assistant: None`。内容现在通过与同族 content-to-text 辅助函数相同的规则归一化，不携带文本的
  回合会像仅上传的消息一样被跳过。
  ([#7985])

- **GitHub：** GitHub 仓库绑定按不区分大小写匹配。智能体注册表此前按原始仓库字符串建立索引和
  查找，`acme/widget` 的绑定永远匹配不到 `Acme/Widget` 的 webhook，事件被无错丢弃。查找两侧的
  仓库名现在都会转为小写。
  ([#7982])

- **网关：** 调度器存储失败时批量取消仍会运行。此前运行完成钩子会先等待
  `scheduled_task_service.handle_run_completion`，再等待
  `batch_continuations.source_finished`，因此调度器存储中断会中止该钩子，被硬停止的
  运行其已认领的后续任务停留在 dispatching 状态而未被取消；现在调度器通知为
  尽力而为，批量取消始终会运行，且其自身的失败会被隔离并可追踪。([#7971])

- **记忆：** `make doctor` 现在会校验所选记忆后端的配置。`MemoryConfig` 把
  `backend_config` 作为无类型数据接收，因此在把 `manager_class` 切换到 OpenViking
  后遗留的过期 DeerMem 键，只会在 `MemoryMiddleware` 于对话中途构造 manager 时才
  暴露——此时模型 token 已被消耗，而 doctor 仍报告 Ready。Doctor 现在会运行后端
  自身的无副作用校验器（`OpenVikingConfig.from_backend_config`），在接受一次智能体
  回合之前报告问题键；没有静态校验器的后端以及已禁用的记忆会被跳过。([#7965])

- **子智能体：** 受管子智能体名称若为 Windows 保留设备名（`CON`、`PRN`、`AUX`、
  `NUL`、`COM1-9`、`LPT1-9`），现在会在创建时被拒绝。`normalize_managed_subagent_name`
  在 `for_creation=True` 时会应用 `windows_incompatible_segment()`，由文件与 SQL
  存储的 `create` 以及 `POST /api/subagents` 路由在任何磁盘写入之前强制执行，因此
  创建会以校验错误失败，而不是成功产生一个 Windows 主机无法物化的名称。对旧版本
  创建的名称，读取、更新和删除仍保持宽松。([#7959])

- **渠道：** 渠道管理器发出的 Gateway 调用保持不走环境代理。控制面 HTTP 客户端和
  `langgraph_sdk` 运行客户端此前保留 `trust_env` 的默认值，因此 `HTTP_PROXY` 会
  拦截发往回环 Gateway 的提交。回环与私有 Gateway 现在使用显式的
  `trust_env=False` 客户端——SDK 路径保留其重试、超时和 User-Agent——外部
  Gateway 则保留原装客户端。回环 URL 策略移至 `deerflow.utils.http_policy`，
  aio_sandbox 导入保持惰性，因此导入 `ChannelManager` 不再加载整个沙箱 provider
  栈。([#7877])

- **沙箱：** host-bash 路径守卫不再拒绝解析后表达式中紧跟闭合符的除法。
  `python3 -c 'print((3+4)/2)'`、`node -e` 与 Perl 单行程序以及 `$((...))` 算术此前
  会被拦截，因为 `)`、`]` 或 `}` 之后的 `/2` 匹配了单段绝对宿主路径（此前的豁免只
  覆盖单引号 awk 程序）；守卫现在对简单 shell 算术和完全单引号包裹的
  Python/Node/Perl 内联程序授予该豁免，同时继续拒绝由变量拼出的路径
  （`cat "${REVIEW_ROOT}/2"`）和字面量标记（`ls /2`）。([#7448])

- **docker：** 从本地 checkout 构建的镜像不再包含本地配置。`.dockerignore`
  此前没有排除 `config.yaml`、`config.yaml.bak`、`extensions_config.json` 和
  `mcp_config.json`，因此配置放在旧位置 `backend/` 时，`COPY backend ./backend`
  会把模型 API 密钥和 MCP 凭据写进每一层 gateway 镜像；`frontend/.env.local`
  也以同样方式进入前端镜像。现在根目录和 `backend/` 下的这些文件、任意层级的
  `.env*.local`、`frontend/*.pem`，以及扩展管理器拒绝写入扩展快照的凭据文件都会
  被排除。本地构建的前端镜像不再内联 `frontend/.env.local` 中的 `NEXT_PUBLIC_*`
  值；Docker 栈通过同一个 nginx 源提供前端和 Gateway，不需要这些变量。CI 发布的
  镜像不受影响；已推送或分享过的本地镜像请重新构建。([#7958])
  

- **智能体：** 循环检测、运行 token 预算、模型服务安全限制或输出长度限制触发停止后，
  未完成的 Todo 不再触发额外的模型调用或工具执行。Todo 状态仍会保留，
  用户可在后续运行中继续处理。([#7953], [#7955])


- **运行时：** 瞬时数据库故障在已完成操作上遗留的占用，不再阻止对话接受新的运行与修改。
  同一 Gateway worker 上针对该对话的下一个请求会重试释放，在禁用租约心跳的单 worker 部署中
  同样生效。([#8068])


- **渠道：** 飞书/Lark 的长回答不再丢失。此前卡片文本没有长度上限，并以 ASCII 转义
  序列化，约 4,400 个中日韩字符就会让卡片请求超过飞书 30 KB 的限制（`230025`）：
  最终更新及其回复兜底都会被拒绝，运行中卡片停留在最后一次流式内容或只剩 `▉`。
  现在卡片不再转义中日韩字符，并按其在请求中占用的字节计算预算。流式更新只显示能
  放下的部分；更长的最终回答会在同一条消息下以最多 10 张卡片按行续发，重试会从
  已送达的卡片之后继续。
  被卡片切分切断的围栏代码块现在在每张卡片上都渲染为代码，而不再把围栏泄漏进正文：`_split_card_text` 逐
  行跟踪开启的围栏（三个及以上反引号或波浪线标记，无论是否缩进；信息串中含反引号的反引号围栏仍视为行内代
  码），在一张卡片末尾对未完成文本的仍开启块予以关闭，并在下一张卡片顶部以相同的标记、
  缩进与语言标签重新开启；闭合行会计入卡片预算，绝不会在会留下空块的位置切分，过长的行会在其最后一个内容
  行处切分而不是切在围栏行内。超出 `FEISHU_MAX_CARDS_PER_REPLY` 而被裁剪的最后一张卡片会重新开启它所延续
  的块，截断标记位于该块之内。([#7798], [#9783])
  

- **子智能体：** 受委托任务的对话模型改为在事件循环之外构建。
  `SubagentExecutor._create_agent` 此前内联构造 provider，而 provider 构造可能读取
  本地凭证——Codex provider 在构建时会加载 Codex CLI 的 `auth.json`——因此每个
  受委托任务在首次模型调用之前都会在共享子智能体循环上做同步文件 IO，卡住该循环上
  的所有并发回合。构造现在通过 `run_assembly` 运行，被取消的构造仍然绝不会启动
  推理。([#7967])

- **书签：** 自动书签标签不再拆散代理对。80 个 UTF-16 单元的标签截断可能落在增补
  平面字符的两组代理码元之间，存下损坏的标签；现在截断会在会拆散其配对的字符之前
  停下，且未配对的 UTF-16 代理在保存副本及其标签中都替换为 U+FFFD。([#7966])

- **目标：** 目标完成与 Artifact 交付现在校验实际存在的内容。交付回执和 Gateway 的
  已验证交付检查此前只统计 `present_files`，因此用新的 `present_shared_artifact`
  工具完成的交付会被判为“无已验证的 Artifact 交付”；两个工具现在都通过
  `DELIVERY_PRESENTATION_TOOL_NAMES` 统计，worker 的验证要求为
  `verified_presentation_matches_produced_output`，并且会告知目标评估器：登记批次、
  job、任务或定时接续并不证明目标已完成。`present_shared_artifact` 会把文件从同一
  用户的另一对话的 `/mnt/user-data/outputs/` 复制到当前对话的 outputs，由调用方
  提供的 SHA-256 校验锚定，上限 2 MiB，并在两侧做路径与竞态检查。([#7961])

- **知识：** `format_result` 在某条命中放不下之后仍继续装填后续命中。证据预算循环
  此前在第一条超出剩余预算的命中处即中断，导致一条长结果掩盖其后所有仍能放下的
  更短命中；现在它会跳过超长命中并继续，按 provider 顺序检查前 100 条输入命中
  （包括被跳过的），使保留摘录的长度和来源 id 不受剩余预算影响，且省略提示使用
  剩余空间，而不是挤占完整证据。([#7942])

- **jsonify：** 数据集读取器在事件循环之外构建其 `httpx.AsyncClient`，并会关闭一个
  在取消期间构建出的客户端。HTTPX 同步加载 TLS 信任，因此在循环上构造会阻塞其他
  请求；构造作为自有任务运行，被取消的调用方会等待受 shield 保护的任务，关闭已
  产出的客户端再向上传播，并在反复取消之间保留清理诊断。([#7932])

- **沙箱：** 受限 AIO 创建在不可能已创建代理时、或在代理被确认移除之后（包括后续
  网络清理失败的情形）会返还其端口预留。受限模式此前保留每一个失败预留，因为代理
  可能已占有该端口，导致反复尝试耗尽端口范围。状态不确定的代理会在本地清理台账中
  保留其预留，直到带所有权围栏的缺席拆除完成或后端进程重启；destroy 会把预留令牌
  转移到其拆除条目，因此迟来的启动失败无法释放后继者的端口。([#7917])

- **子智能体：** 排队等待子智能体容量的等待者会在取消传播之前，完成移除其队列条目
  并归还任何已转移的槽位。超时清理此前内联运行，因此在其等待容量锁期间到达的取消
  会丢弃清理，使等待者留在队列中或已转移的槽位未释放。清理现在以取消安全的方式
  运行，等待容量锁时不设自身期限；一旦等待者与槽位归属落定，超时清理期间的调用方
  取消优先于报告队列超时。([#7900])

- **渠道：** 企业微信群消息现在拥有独立的会话。此前每条消息都把发送者的 userid
  同时用作会话 ID 和话题 ID，因此在没有群绑定加以区分的情况下（免认证模式、
  `require_bound_identity: false`，以及旧版群绑定），成员的私聊和其发过言的所有群
  共用同一个 DeerFlow 线程：群内回复可能用到该成员私聊或其他群的内容，失去原始
  frame 的回复也会被发到私聊。现在群以 `chatid` 为键、每位成员一个线程，私聊线程
  保持不变。通过各自 `/connect` 绑定的群保留原有线程；覆盖该机器人所有群的旧版
  群绑定会在每个群中开始新线程。([#7794])


- **记忆：** DeerMem 在替换已保存记忆之前会拒绝包含重复事实 ID 的备份，无论条目顺序如何。([#8151])


- **记忆：** 导入不含 `facts` 数组的备份现在返回 HTTP 422 并保留已保存的记忆。显式的空数组
  仍会清空所选的事实桶。([#8131])


- **记忆：** 当 `agent_name` 是 Windows 保留设备名（`NUL`、`CON`、`COM1` 等）时，创建该作用域的
  两个路由——`POST /memory/facts` 与 `POST /memory/import`——现在会以 `422` 拒绝智能体作用域的
  记忆写入。DeerMem 会把该作用域解析为 `{storage}/users/{uid}/agents/{name}/facts` 并在首次写入
  时创建；此前的字符类检查放行了这类名称，写入抛出 `FileNotFoundError`，端点返回含义不明的
  `500`。该检查复用 `windows_incompatible_segment()` 并在所有平台上生效。读取与删除路由保持
  宽松，因此旧版本在 Linux 主机上存储的保留名作用域仍可导出和清除。([#7941])


- **技能：** 自定义技能名若是 Windows 保留设备名（`nul`、`con`、`com1` 等），现在在创建技能时
  即被拒绝——包括 `skill_manage` 的 `create` 与 `.skill` 归档安装，且在所有平台生效。此前的
  连字符命名语法允许这类名称，而技能名会成为 `custom/` 下的目录，因此在 Windows 上创建会
  “成功”却并未产生目录，其内部首次写入即以 `FileNotFoundError` 失败；在 Linux 上安装虽然成功，
  却永远无法复制、挂载或导出到 Windows 主机。归档路径还会拒绝在任何主机上都无法创建的成员
  路径段，与支持文件写入的做法一致。读取与删除现有技能保持宽松，因此旧版本在 Linux 主机上
  创建的这类技能仍可查看和删除。([#7945], [#7948])
  

- **UI：** 扩展详情视图以返回按钮打头，其标签条在窄屏上不再撑宽页面。此前详情视图
  以页面级刷新按钮打头、旁边是对齐偏差 3px 的返回按钮，保留了一个在此处过滤不了
  任何内容的目录搜索，且标签条在窄屏上强制出现横向滚动条。刷新移到另一端，详情
  视图新增图标、包名和容纳安装指南的状态提示，标签条在其内部滚动并在尺寸变化时
  重新对齐活动标签，刷新在 `sm` 以下折叠为图标且可访问名称保持不变。([#7936])

- **技能：** 技能读取提取会把工具结果与其所在响应自己的调用配对。`extract_skills`
  此前在整个消息列表上构建单一的 id 到路径映射，但工具调用 id 在每个助手响应内
  唯一，因此后来复用同一 id 的读取会覆盖先前的：先前的技能从台账中静默消失，而其
  正确的 `ToolMessage` 记录“mismatched skill read metadata”。该映射现在从每个
  `AIMessage` 自己的调用重建，`ToolMessage` 会向最近的前置响应解析。([#7929])

- **记忆：** PII 脱敏对排队工具参数的遍历改为迭代而非递归。递归树遍历在深度嵌套的
  工具调用参数上可能超出 Python 递归限制并抛出异常而不是脱敏；`_redact_strings`
  现在使用显式栈，以清晰的错误拒绝循环参数树，并返回按调用区分的变更标志，使
  未变更的消息与调用方共享而不是重建；禁用或未配置脱敏时原样返回队列。([#7928])

- **记忆：** DeerMem 备份导入现在会恢复在备份导出之后被编辑过的事实。导入此前用
  备份的快照修订号作为已存在事实的 upsert 前置条件，因此已前移越过导出点的线上
  修订会使写入失败，已保存的内容无法恢复；导入现在对已存在事实读取当前快照的
  修订号，而新事实仍无条件插入。备份的 `fact.revision` 值会在开始时校验为 >= 1 的
  整数。([#7921])

- **前端：** 在取消之前发出的后台任务轮询，不再用取消前的“working”快照覆盖已确认
  的“cancelled”快照。在用户取消之前开始的详情或列表读取可能在变更成功处理器之后
  才返回，因此展开的卡片把任务重新显示为活跃，轮询也会恢复，直到后续响应将其
  纠正。`useCancelBackgroundTask` 现在会在写入已确认条目之前，等待该对话
  `["background-tasks", threadId]` 前缀的 `cancelQueries`；随后的失效操作保持
  不变，因此已挂载的卡片仍会从服务器刷新。([#7914])

- **Provisioner：** Provisioner 在 Windows 宿主上运行时，Kubernetes `hostPath` 值
  保持 POSIX 风格。`join_host_path` 此前用运行中操作系统的原生路径模块拼接
  POSIX 风格的基路径，因此 Windows 会把反斜杠路径写进 pod spec——Linux kubelet
  无法解析这些路径。同样的 `os.path` 泄漏也存在于 `_host_base_dir_for_extra_mounts`、
  `_is_path_under_base`、额外挂载校验和 PVC `subPath` 计算中；现在所有非 Windows
  风格的路径都经过 `posixpath`，`PureWindowsPath` 分支仅保留给真正的 Windows
  基路径。([#7905])

- **社区工具：** InfoQuest 的抓取、网页搜索和图片搜索在事件循环之外构建其
  `httpx.AsyncClient`。协程内的内联构造会在智能体循环上同步加载 TLS 信任存储
  （本地探测中每次调用约 125 ms）；构造移至 `asyncio.to_thread`，与 RAGFlow、
  LightRAG、You.com、GroundRoute 和 Webz 一致。请求、清理、超时和响应仍留在事件
  循环上。([#7899])

- **技能：** data-analysis 技能以完整代际发布其 DuckDB 缓存。写入器先关闭，然后
  完整代际与表映射才通过 `.data-analysis-cache/generations-v1/` 下的原子 manifest
  替换一起变为可见，因此后续调用以只读方式打开完整代际，重叠的读取者可以在另一
  分析仍在运行时复用它；无效 manifest 或损坏的数据库会从源重建。失败的私有构建
  会被移除而完整代际被保留，使活跃读取者保持有效；更旧的扁平缓存被忽略并重建，
  且不删除旧文件。([#7861])

- **摘要：** 压缩改为从文档的原生文本而非其序列化块形式生成摘要。摘要源转换现在
  使用的消息副本会在 PII 脱敏与分块之前，按原始块顺序包含文档 `text`/`content`
  明文、标题与上下文；即使源主体不可读、缺失或畸形，非空字符串标题与上下文仍会
  保留；不受支持的源主体不会被字符串化。`content` 源只贡献直接字符串和 `text` 块；
  嵌套的 `document` 块不会被遍历，压缩仍不解码二进制文档，也不抓取远程媒体。
  ([#7825])

- **飞书：** `receive_file` 下载完入站图片和文件后会清空 `msg.files`。按键下载此前
  替换了 `msg.text` 中的 `[image]`/`[file]` 占位符，但把残留的
  `{"image_key":...}`/`{"file_key":...}` 描述符留在 `msg.files` 中，随后通用的
  基于 URL 的 `_ingest_inbound_files` 步骤会重新遍历它们，找不到 `url`，并为每个
  文件记录一条虚假的 `reader returned no data` 警告。与钉钉及
  Slack/Telegram/Discord provider 的处理一致。([#7804])

- **沙箱：** 使用显式授权技能视图的新 AIO 运行，在启用惰性初始化时，不再于首次调用
  沙箱工具前创建或获取沙箱。已有沙箱绑定和需要上传技能的提供方继续保留原有的即时同步行为。
  ([#7782])


- **解析：** 后续问题建议与 `/goal` 评估器会保留出现在 JSON 字符串值内部的字面 `<think>` 标签
  （例如回答中引用该标签的场合），同时仍然移除 JSON 外围的推理内容。字符串内未闭合的字面标签
  不再截断文档并导致解析失败；载荷之外的推理内容仍照旧剥离并截断。([#7907])


- **网关：** 属于 Windows 保留设备名（`NUL`、`CON`、`COM1` 等）的调用方指定线程 ID 现在会在
  共享的 `validate_thread_id()` 边界被拒绝。此前这类 ID 能通过校验，但在 Windows 主机上创建
  工作区时以 `FileNotFoundError` 失败。该检查复用 `windows_incompatible_segment()` 并在所有
  平台上生效，因此在 Linux 主机上创建的保留名 ID 线程，升级后在读取/恢复/上传路由上会校验
  失败（删除仍可用）。([#7892])


- **社区工具：** Browserless 抓取与截图客户端在事件循环之外构建其
  `httpx.AsyncClient`，且构建期间的取消仍会关闭 worker 线程所构建的客户端。HTTPX
  同步加载 TLS 信任，因此在循环上构造会阻塞所有其他请求；构造作为自有任务运行，
  被取消的调用方等待受 shield 保护的任务，关闭其产出的任何客户端，然后才让取消
  传播，因此连接池不再泄漏。([#7913])

- **MCP：** 个人 MCP 传输在事件循环之外加载其 TLS 信任。`_PersonalTransport` 此前
  在构造时内联构建 `httpx.create_ssl_context(trust_env=False)`，同步的信任存储读取
  会阻塞循环；现在该上下文在首个请求时通过 `asyncio.to_thread` 在锁保护下惰性
  创建，并由并发请求共享。([#7909])

- **crawl4ai：** `Crawl4AiClient` 通过 `asyncio.to_thread` 构建其每次抓取使用的
  `httpx.AsyncClient`。构造函数会同步加载 TLS 信任存储，因此在智能体事件循环上
  构建会因读取 CA bundle 而阻塞所有其他请求；请求与清理仍留在循环上。([#7906])

- **扩展：** 智能体团队扩展中的共享状态写入在被预算检查拒绝时会回滚。
  `shared_state` 中的 `publish()` 和 `update()` 此前在 `check_budget()` 之前就修改
  内存中的 `team['public_state']`，因此一次超出预算的拒绝（16,000 JSON 字节或
  24,000 共享上下文字节）会把超限条目留在 `state['entries']` 中——对团队造成永久
  发布封锁——并过早递增条目的修订号、改动其内容，在更新重试时产生虚假的乐观并发
  冲突。发布失败现在会弹出已追加的条目并递减修订号，更新失败则恢复原条目。
  ([#7902])

- **渠道：** 微信渠道忽略非有限的服务端长轮询超时提示。`longpolling_timeout_ms`
  此前直接经过 `float()`，仅处理了 `TypeError`/`ValueError`：巨大的 JSON 整数会在
  消息循环和游标写入之前抛出 `OverflowError`，导致同一批次被永远重复轮询；
  `Infinity`/`NaN` 会被存储并把下一次请求超时变成 `inf`/`nan`。服务端提示现在
  遵循渠道已应用于配置时间值的同一正有限规则，保留先前有效的超时。([#7898])

- **模型：** 受管 OpenAI GPT-6 预设改经 Responses API 路由。`openai` 预设现在识别
  `gpt-6-astra`、`gpt-6.1-sol`、`gpt-6.1-terra`、`gpt-6-sol` 和 `gpt-6-luna`，
  连接探测与对话（包括工具调用和工具结果后续）均使用 Responses；此前这些 ID 走
  Chat Completions，在该服务上会失败。Astra 与 GPT-6.1 Sol 要求思考并默认
  `medium`，其余三个也接受 `none`，通用 `minimal` 映射为 `low`；即使存储的推理
  力度路径不同，显式推理力度仍胜过预设默认值；Flash 模式得到遵循，采样覆盖项会被
  归一化。未知 ID、更旧的 OpenAI 预设和自定义端点保持现有行为。([#7870])

- **MCP：** 在会忽略 `FOR UPDATE SKIP LOCKED` 的 SQLite 上，MCP 通知认领现在加有
  围栏：两个 worker 可能在任何一方写入前读到同一到期代际，双方以不同的租约令牌
  返回它，而过期的 flush 可能覆盖胜出所有者的令牌或阶段。现在每个候选都以条件
  UPDATE 认领，围栏基于所观测的事件版本、通知状态、分发版本以及不存在或已过期的
  通知租约，因此对端的认领或更晚记录的事件会胜出，落败的认领不产生副作用。认领
  还基于所观测的 `next_notification_at` 加围栏，被暂停的认领无法绕过对端的重试或
  defer 退避；PostgreSQL 保留其行锁路径。([#7859])

- **记忆：** DeerMem 消息处理把无 content 的消息当作空文本，而不是字面字符串
  `"None"`。`extract_message_text` 此前回退到 `str(content)`，而 `str(None)` 为
  真值，因此这类消息会在下游每个 `text if text else ...` 回退中幸存，并像用户所写
  的一样进入信号检测和记忆更新提示。该辅助函数现在返回 `""`，与
  `message_content_to_text` 及 mem0 副本一致。([#7854])

- **lark：** Windows SID 查询在账号名无法按 UTF-8 解码时仍能工作。
  `_resolve_current_user_sid` 此前以文本模式运行 `whoami /user /fo csv /nh` 且未
  指定编码，因此在中文 Windows 宿主上——`make dev` 以 `PYTHONUTF8=1` 启动
  Gateway，而 `whoami` 用控制台的 ANSI 代码页写账号名——严格解码在子进程读取线程
  内抛出异常，stdout 返回 `None`，凭证树加固遍历在任何目录被创建或加固之前就以
  `AttributeError: 'NoneType' object has no attribute 'strip'` 失败。捕获现在固定
  编码并指定 errors 策略；SID 与分隔符是纯 ASCII，因此替换无法解码的账号名无害。
  ([#7845])

- **智能体：** 当生产方对缺失 ID 的写法不同时，工具结果仍与其调用配对。中间件
  生产方把缺失的 provider ID 写为 `""`（规范形式）、字面 `"None"`（`id` 键为
  null）或 `"missing_tool_call_id"`（artifact、deferred 和知识中间件）；此前只有
  `""` 能进入配对环节，因此携带任一哨兵值的结果都被当作孤儿丢弃，中间件的指引被
  中断占位符替换。三种写法现在都经过同一规范化，供配对门控、候选比较和回合完整性
  计数使用。([#7837])

- **MCP：** 缺少 `mimeType` 的 MCP 内嵌资源或资源链接不再使整个工具调用失败。该
  字段在 MCP 规范中是可选的，但 blob 守卫此前在其缺失时抛出异常并丢弃结果的其余
  部分，包括服务器随之返回的文本块；缺失的媒体类型现在降级为
  `application/octet-stream`，与资源链接分支已有的处理方式相同。([#7800])

- **技能：** 存在但无法读取的 `extensions_config.json` 不再静默重新启用所有被禁用
  的技能。配置加载失败时，列表此前回退到解析后的默认值（`enabled=True`），因此
  文件中一个不相关的缺陷——畸形的 `mcpServers` 条目、多余的尾随逗号——会把运维者
  已禁用的技能重新打开。运行时门控现在采用 fail closed：技能保持列出，但一律不
  启用，与沙箱投影对同一错误的处理一致。Gateway 技能读取端点会重新校验配置并保留
  通用 500（宿主路径只出现在服务器日志中），两种降级模式都记录失败形态而不是异常
  文本，因为 `ExtensionsConfig.from_file` 会在校验之前解析 `$VAR` 占位符。
  ([#7705])

- **记忆：** Honcho 搜索把读取策略应用于畸形的结果元数据。HTTP 客户端现在会在
  返回结果之前拒绝 `metadata` 既非对象也非 null 的搜索结果，因此
  `failure_policy.read` 也覆盖元数据形状类失败：fail-open 时不返回任何搜索结果，
  fail-closed 则抛出 `MemoryReadError`，且后面出现的畸形结果不再暴露部分结果集。
  诊断信息会指明结果索引和字段，但不回显元数据或记忆内容。([#7890])

- **社区工具：** You.com、GroundRoute 和 Webz 搜索工具在事件循环之外构建其
  `httpx.AsyncClient`。协程内的内联构造会在智能体循环上同步加载 TLS 信任存储
  （本地探测中每次调用约 125 ms），阻塞其他请求。构造移至 `asyncio.to_thread`；
  请求、清理、超时和响应仍留在事件循环上。([#7889])

- **前端：** Working… 运行计时从运行的服务端起始时间开始。再次观察到活跃运行的
  聊天（重新挂载、切换对话、重新加入）此前从浏览器当前时间开始计时，丢掉了运行
  已经耗费的时间。`useThreadStream` 现在从运行列表中暴露活跃运行的 `created_at`，
  计时起点回移到该时间；起点从不会前移，因此在当前视图中提交的运行保留其本地
  起点。([#7888])

- **沙箱：** 容器 CLI 缺失或无法执行时，本地容器后端会释放已预留的端口。spawn
  抛出的 `FileNotFoundError` 和 `PermissionError` 此前在端口预留返还之前逸出，使
  已发布端口在进程其余生命周期中泄漏。只有 open 模式创建选择启用该行为，因为受限
  沙箱的代理可能已占有该端口。([#7887])

- **摘要：** 上下文压缩在 Gateway 事件循环之外构建其摘要模型。压缩从共享循环上的
  `abefore_model`/`aafter_model` 运行，其异步候选循环此前内联构造摘要 provider；
  `create_chat_model` 在构造时可能读取本地 CLI 凭证（Codex `auth.json`、
  Claude Code 凭证文件），因此一次自动压缩会为该读取卡住所有其他请求。构造现在经
  `_amodel_for` 在装配池上运行；锚点与失败缓存语义不变，坏候选仍会落到下一个，
  推理仍在循环上等待，同步路径保持内联构建。([#7874])

- **前端：** 历史回填不再覆盖活跃的子任务步骤。延迟的 `fetchSubtaskSteps` 回填
  此前把持久化步骤（有界预览）合并到任务在其运行期间已收集的步骤之上，因此完整
  的活跃步骤可能被过期预览挤掉。子任务更新现在携带 `stepSource`（默认 `live`，
  回填调用为 `history`），历史合并会让活跃步骤胜出；子任务卡片保留更完整的活跃
  视图。([#7864])

- **GitHub 研究：** github-deep-research 技能的 `tree` 命令会披露被截断的目录树，
  而不是静默剪掉。超出其自身 100 条上限的输出以
  `[Tree output limit: additional entries omitted]` 结尾，被 GitHub 截断的树会
  追加 `[GitHub truncated the tree; additional entries may be missing]`，技能说明
  要求在从不完整的树得出结论之前分别查看各子目录。([#7815])

- **Todo：** 无法使用的已存储 todo 列表不再使某个对话的每次模型调用失败。`todos`
  通道此前可直接通过 `POST /threads/{id}/state` 和运行输入写入而无形状校验，todo
  中间件在 `before_model` 和 `after_model` 中都用 `entry.get(...)` 读取它，因此
  非对象条目或非列表值会在每次模型调用时抛出 `AttributeError`，对该对话永久生效。
  调用方写入的 todo 现在在 `_normalize_external_todos` 中与 `goal` 一同校验——
  对象组成的列表须带字符串内容与已知状态，否则返回 HTTP 400——中间件忽略任何其他
  存储形状的条目，因此在该边界之前写入的检查点和直接集成仍能运行。token 用量归因
  以同样方式规范化存储列表，服务端拥有的元数据剥离在规范化之后按条目重新应用，
  因此调用方无法在 todo 上持久化 `additional_kwargs.original_user_content`、
  `untrusted_input` 或 `artifact.knowledge_sources`。([#7803])

- **扩展：** 上下文压缩观察者现在能知道压缩发生在哪个任务里。在 Lead 运行或子 Agent
  内部，观察者收到的是该任务的存储，而不再是分离存储；`CompactionEvent` 新增
  `task_id`、`run_id`、`thread_id`（默认 `None`），取自宿主放进每个任务存储的
  `TaskInfo`，即使没有注册生命周期贡献者也会放入。手动 `/compact` 仍收到分离存储，
  id 为 `None`。`deerflow-extension-api` 升级到 0.2.10，已有扩展不受影响。([#7831])


- **标题：** 对话标题生成在 Gateway 事件循环之外构建其配置的模型。标题生成在
  智能体图内（`aafter_model`）运行且此前内联构造模型，而 `create_chat_model` 在
  构造时可能读取本地 CLI 凭证（Codex `auth.json`、Claude Code 凭证文件），因此
  每个新对话的第一轮都会在共享循环上做该读取，其他请求只能等待。provider 现在通过
  `run_assembly` 构建，即一次性辅助函数、技能审核、目标评估器和 `start_run` 已在
  使用的装配池。推理仍在循环上等待，同步路径不变。([#7813])

- **渠道：** 钉钉 AI 卡片模式（`card_template_id`）下，卡片请求失败（例如缺少卡片权限或钉钉服务异常）时
  不再丢失回复。dingtalk-stream 会记录失败的卡片请求后按成功返回，因此文本形式的运行中提示和最终答案的
  `sampleMarkdown` 兜底都不会执行。现在渠道自行发送卡片请求，并在失败时回退。([#7781])
  

- **harness：** 重试失败条目不再重新打开已取消的持久子智能体批次。`retry_item`
  此前只保留已暂停批次的状态，因此重试已取消批次中的失败条目会把批次改回
  `queued`，worker 随即认领并执行该条目，批次最终变为 `completed`。现在对已取消
  批次的重试路由返回 409，包括 SQLite 上取消在重试进行中提交的情况；工作区也不再
  为这些条目显示重试按钮。在已完成、失败、运行中或已暂停批次中重试的行为不变。
  ([#7792])


- **网关：** 运行指定的自定义智能体不存在或名称无效时，现在会明确说明原因。此前向一个
  自定义智能体已被删除的对话发消息，或传入格式错误的 `agent_name`，即使与知识库范围无关，
  也会返回 422 和 "knowledge_scope assistant configuration could not be resolved"。现在
  422 会提示 `Agent '<name>' not found`、`agent_name` 无效，或智能体配置无法加载。([#8087])


- **前端：** 重试被拒绝的 Queue/Steer 草稿时会以当前运行为目标。因运行已结束而被
  HTTP 409 拒绝的提交，其尝试此前仍绑定到已结束的运行，因此重发保留的草稿每次都
  再次失败；明确的冲突现在会在下一次发送之前释放该尝试，而不确定的网络失败保留
  原运行、请求 ID 和上下文，使重试能够核对同一份已接受的输入。([#7790])

- **子智能体：** 在与隔离循环的竞争中胜出的后台任务取消，现在会终止该条目。`Future.cancel()` 只有在
  循环尚未取走协程时才会胜出，而在这个窗口内没有任何代码写入终态或打开清理栅栏，注册表条目因此停留
  在 `PENDING`：任务轮询器耗尽全部预算，`cleanup_background_task` 拒绝移除非终态条目。现在先于循环
  胜出的取消会从隔离循环发布 `CANCELLED`，而在取消事件置位之后才启动的执行体拒绝创建执行任务，因此
  栅栏打开后不会再有 worker 占用容量名额。([#7788])

- **认证：** 已被禁用的管理员现在可以被降级。最后一个管理员守卫此前对任何管理员行都生效，而不看
  `disabled` 标记，因此撤销一个被停用账号的管理员角色（例如为了以非管理员身份重新启用）会以 409
  失败，同时仍有一位活跃管理员在任；该守卫现在只作用于活跃管理员，最后一位可用管理员仍受保护，
  既不能被降级也不能被禁用。([#7769])

- **技能：** 技能审核与 goal 评估器此前在 Gateway 事件循环上构建自己的聊天模型。`scan_skill_content`
  和 goal 评估器都在行内直接构造模型，而某个 provider 在构建时会读取本地凭证文件（Codex 会读取
  Codex CLI 的 `auth.json`），这把每一次被扫描的技能编辑、回滚、安装或智能体托管的写入——以及每
  次 goal 运行的评估器构造——都变成了共享循环上的同步文件 IO，阻塞其他请求和流。二者现在与一次性
  辅助函数一样通过 `run_assembly` 构建；判定结果、fail-open/fail-closed 策略与取消行为均不变。
  ([#7767])

- **渠道：** 因对话已有运行在途而被拒绝的 IM `/goal` 设置或清除命令，现在会说明拒绝原因，而不是
  报告一个笼统的失败。回复文本（“A task is still running. Wait for it to finish before changing the
  goal.”，含其中文表述）会按绑定所有者的区域设置本地化，只匹配 Gateway 已知的 409 冲突文本，因此
  不会回显私有服务器的细节；goal 保持不变，被拒绝的命令也不会自动重试。([#7741])

- **社区工具：** RAGFlow 和 LightRAG 检索客户端在 worker 线程中构造其 HTTPX 客户端，把同步的 TLS
  信任（证书）加载移出事件循环；请求执行与会话清理仍留在循环上。([#7738])

- **运行时：** 过期的运行事件生产者会依据持久化的 Run 化身（incarnation）、生产者纪元与状态进行
  栅栏防护，因此来自已输掉接管或其运行已被删除的生产者的 Journal 刷新会被拒绝，而不会覆盖幸存的
  流；即使采用新的 `run_events.producer_fencing: "off"` 默认值，这一应用层检查也始终生效。在
  PostgreSQL 上，`producer_fencing: "strict"` 还会在离线切换之后于数据库层针对裸 SQL 和不知情的
  旧版写入方强制执行栅栏：先停掉所有 Gateway，用共享的 `run_events.producer_cutover_id` 运行
  `backend/scripts/run_producer_fencing.py`，再以同一 ID 全部重启（迁移 0049 和 0050；降级或
  cutover ID 不匹配会导致启动失败）。检查点与分支历史导入绑定到持久的对话操作预约，首个人类轮次
  之前的消息保留合成的轮次 0，异步 ORM 连接接受 `postgres://` 和 `postgresql://` URL，同时保留其
  `sslmode` 并拒绝显式的 `channel_binding` 选项。([#7619])

- **中间件：** 触到输出上限的纯文本回答现在会结束运行，而不再重新拉起 todo 流程。没有工具调用的
  截断响应此前会漏掉 `model_length_termination` 标记，todo 中间件于是把它当作提前结束，注入一条
  完成提醒并再次调用模型；该标记现在也覆盖纯文本上限的情况，可见文本被保留且不追加长度提示，
  todo 与提醒保持不动。([#7605])

- **智能体：** `PUT /api/agents/{name}` 传入 `"description": null` 时现在会把描述重置为
  空。此前会把 null 原样保存，而智能体配置不接受该值，导致之后每次加载都失败：更新本身、
  GET 和修复性更新都返回 500，文件后端会把它从智能体列表中漏掉，数据库后端会让该用户的
  整个列表失败，与它的对话也会失败。已以 null 描述保存的智能体现在可以重新加载。([#7638])


- **沙箱：** 被取消的原生 Run 现在会在释放执行租约之前，停止其拥有的 AIO 与 POSIX 本地 bash
  进程，包括普通的 `nohup` 子进程。来自此前成功轮次的并发工作和后台服务不受影响，继续运行。([#7772])


- **智能体：** 当模型提供方在不同轮次复用同一个工具调用 ID（例如每次响应都是 `call_0`）时，
  澄清提问不再覆盖之前的问题。此前其消息 ID（同时也是人工输入的 `request_id`）只包含调用 ID，
  后一个问题会原地替换前一个问题，后一次调用也因此缺少结果。现在 ID 还会包含发起该调用的
  AIMessage；同一调用的重试仍保持原 ID。([#7762])


- **运行时：** 在一次 Steer 之后才结束的 `task()` 子任务会把它消耗的 token 用量计入预算。被 steer
  的任务通过一张回执 `HumanMessage` 汇报，其用量因此从未到达 token 预算读取的派发 `AIMessage`，
  运行可能超出预算；现在回执送达时会把用量合并进派发消息，若压缩已丢弃原始消息，则回退到最新的
  `AIMessage`。([#7776])

- **前端：** 当服务器返回畸形响应体时，失败的技能请求会保留其带类型的 HTTP 错误。错误解析器把
  响应 JSON 读作带类型的结构，遇到非对象体（例如 JSON `null`）会崩溃，导致 HTTP 403 以内部
  `TypeError` 的形式浮出，而不是携带状态码的 `SkillRequestError`；现在错误体先按未知类型读取、
  使用前再做收窄，保留状态码以及上传 API 的软失败契约。([#7774])

- **企业微信：** `send_file` 在无法上传时报告 `False`，而不是 `True`。非最终消息此前会以成功结果
  短路，报告一次从未发生的上传，附件因此从用户依赖的“失败”反馈中被静默丢弃；该方法现在会走到
  常规的连通性检查（无 WS 客户端或无线程帧），与其他所有渠道一致。([#7768])

- **记忆：** 一条取值合法但没有上限的 JSON 整数 `confidence`（例如 `10**400`）不再导致记忆读取、
  导入、提示词构建或相关性排序失败。记忆文档是可编辑的 JSON，对这类值调用 `float()` 会抛出
  `OverflowError`，而置信度强转此前只捕获 `TypeError`/`ValueError`；读取或导入路径上的每一次
  强转现在都取其既有默认值——排序与旧版导入归一化取 0.5，去重合并比较取 0.0。([#7764])

- **运行：** 运行事件端点的 `event_types` 过滤器在查询前会先修剪各条目。逗号切分出的值此前直接
  进入 SQL `IN`，一个带空格的条目（`?event_types=message, tool`）会静默地什么都匹配不到，返回
  200 但审计轨迹被截断；现在条目会被去除空白、空白条目被丢弃，化简为空的过滤器视同无过滤器。
  ([#7758])

- **运行时：** 在送达前被撤回的 Steer 不再把暂停中的原生子智能体搁浅。`wait_tool` 在 steer 挂起时
  会立即暂停所有子任务，但只有已送达的 steer 才会置起恢复它们所需的 `finish_graph` 标记，因此在
  送达前被移除的 steer 会让子任务停在暂停状态、运行永远等待它们。现在当送达时发现既无输入也无
  进行中的 steer，子任务会被释放；已被送达 steer 持有的子任务保持暂停；复用已完成调用 ID 的替换
  闸门不再被视作被更早的 steer 持有。([#7753])

- **智能体：** 序列化 MCP 路由索引中的畸形条目不再让进程内的每一次模型调用失败。
  `McpRoutingMiddleware._normalize_index` 接受任意序列化的路由数据，但非映射的条目（字符串、列表、
  `None`、数字）会在 `.get` 上抛出 `AttributeError`，非有限的 `priority` 会因 JSON 接受 `Infinity`
  字面量而从 `int()` 抛出 `OverflowError`；该中间件按运行构造，任何一种形状都会毁掉整个运行。现在
  非映射条目被跳过，无法强转的 priority 回退为 0，与 `tool_search._routing_priority` 一致。
  ([#7751])

- **智能体：** 嵌套超过 JSON 解析器递归上限的工具调用参数或澄清选项不再中断运行。循环检测、澄清
  与悬挂工具调用修复都会解析模型提供的载荷，而深层嵌套的 JSON 字符串、Python 结构或原生选项标签
  会抛出 `RecursionError`；这些路径现在把它当作任何其他不可用载荷处理——不透明的循环检测键、空的
  重放对象，或跳过该选项——且字典选项的扁平化改用显式栈。([#7742])

- **MCP：** 名为 `runtime` 的 MCP 工具参数可以再次到达服务器。池化 stdio 与后台提交包装器把
  LangGraph 注入的 `ToolRuntime` 放在一个名为 `runtime` 的参数里，这正是 ToolNode 按名注入的
  名字，因此输入 schema 声明了 `runtime` 的工具，其模型取值会被 ToolRuntime 替换并丢失：服务器
  只收到其余参数，`TaskSubmitRequest.arguments` 也同样缺它。注入参数现在改名为
  `deerflow_runtime`（仍通过其 `ToolRuntime` 注解识别），且个人连接的归属守卫按工具查找注入名，
  因为个人 HTTP/SSE 工具保留了 langchain-mcp-adapters 自己的 `runtime` 参数。([#7677])

- **项目：** 当数据目录、`users/`、某个用户目录或用户的 `projects/` 是符号链接时，
  回收站保留期清扫不再删除仍在使用的文档原件。此前它按解析后的路径保护每个文档，
  却遍历未解析的目录树，导致没有任何文档能匹配上，所有超过 24 小时的原件都被当作
  孤立文件删除，Gateway 启动时和 `GET /api/trash/documents` 都会触发。([#7732])


- **对话：** 队列分发开始后，取消某条排队输入不再阻止后续排队输入继续执行。([#7746])


- **运行时：** 并行的 `task()` 调用在经历一次 Steer 后仍保住各自的结果。`wait_tool` 的暂停循环
  给所有子闸门复用了同一个循环变量，于是每个待处理任务都报告最后一个子任务的结果 id，已完成
  任务的 done 回调关掉了错误的闸门；消息 reducer 随后只保留一个待处理结果，模型被告知某个仍在
  运行的子智能体已被中断。现在每次调用保有自己的闸门。([#7755])

- **目标：** `NotificationLocale` 之外的区域设置不再让 IM `/goal` 回复失败。`goal_reply_text` 与
  `goal_status_text` 直接以调用者的 locale 索引措辞表，因此 `ja-JP` 这类不受支持的 locale 会抛出
  `KeyError` 并把内部错误暴露给用户；二者现在会先归一化 locale，再回退到 `en-US`，与 `/connect`
  握手一致。([#7745])

- **引用：** 复制来源引用现在生成保持有效的 Markdown 链接。`formatCitationMarkdownReference`
  原样粘贴标题与 URL，标题里一个多余的 `[` 或 `]` 会提前结束链接文本，含括号的 URL 会提前结束
  目标地址；现在标题会转义方括号，带括号的 URL 改用尖括号形式包裹。([#7743])

- **控制台：** 用量报告能容忍畸形的存量用量计数与定价。由 provider 数据写入的
  `token_usage_by_model` 桶可能装着 `"n/a"`、布尔值、负数或超出 float 范围的 JSON 整数（`10**400`
  在转回 float 时抛出 `OverflowError`），任何一种都会让 `/usage`、`/stats` 和 `/runs` 变成 500；
  不可用的计数现在强转为 0，该运行于是回退到其旧版的运行级总量。非有限的模型定价也会被跳过——
  此前 `NaN` 价格会混入响应体，而 Starlette 的 `allow_nan=False` 会拒绝它。([#7736])

- **持久化：** 在 SQLite 和 PostgreSQL 上，非有限浮点数在每次 JSON 列写入前都会归一化为 `null`。
  各引擎此前以宽松的 `json.dumps` 默认设置序列化 JSON 列（同步 agent-storage 引擎根本没有设置
  序列化器），因此到达 JSON 列的非有限浮点——调用方提供的运行元数据、`goal_verdict`、provider
  用量数字——会被写成裸的 `NaN`/`Infinity` 记号，PostgreSQL jsonb 拒绝它并让整个写入以
  `DataError` 失败，而 SQLite 会静默地原样往返。既有行不会被重写。([#7733])

- **渠道：** 飞书图片与文件上传失败时现在给出可诊断的错误。缺少可用 `image_key`/`file_key` 的
  成功响应此前会以裸 `AttributeError` 浮出，或把空 key 交给 `message.reply`/`message.create` 变成
  `{"image_key": ""}`，且业务失败消息省略了渠道内其他飞书 API 错误都会携带的 `log_id`；这两种
  情况现在都会带着该次上传的 `log_id` 抛出 `RuntimeError`。([#7731])

- **conversation：** Gateway 的对话列表与渠道回复提取现在能在畸形的存量事件元数据下存活。
  `additional_kwargs` 或 `metadata` 不是映射的消息行——由 provider 数据写入的无 schema JSON 列
  什么都能装——此前会抛出 `AttributeError` 并让请求失败；这些字段现在按空处理并给出指明对话与
  行序号的警告，非字符串的消息角色则跳过该行而不是失败。([#7721])

- **项目：** 项目摘要生成器的关闭能在调用方被取消的情况下完成。`stop()` 此前行内执行清空，被
  取消的关闭调用方会留下在途的摘要任务和半拆解的 worker；关闭现在在一个由重复调用方共享的专属
  任务中运行，取消只在队列任务被丢弃、在途工作清空之后才传播，`start()` 会等待进行中的关闭完成
  而不是把 worker 生成进正在关闭的进程。([#7684])

- **项目：** 回收站保留策略在应用配置不可读取时不再回退到默认值。回收站清扫通过一个会吞掉任何
  配置失败并返回 `ProjectsConfig()` 的辅助函数读取 `trash_retention_days`，因此一次暂时不可用的
  配置会把运维者 365 天的保留期静默缩短到 30 天默认值并清掉更老的文档；该策略现在在 worker 线程
  上读取，在真实策略可用之前清扫会被跳过。([#7683])

- **前端：** 当 provider 跨轮次复用工具调用 ID 时，工具结果保住自己的身份。结果此前以
  `tool_call_id` 为键，重复的 ID 会把独立的轮次折叠在一起：较晚的结果挂到较早的工具卡片上，去重
  还会丢弃不同的结果。ToolMessage 现在以自己的消息 ID 标识——journal 在返回对象上分配一个，使
  检查点与信息流保持一致——且执行时间线与写文件预览只在发起该调用的 assistant 消息出现范围内
  解析调用 ID；对外协议 ID 不变。([#7672])

- **流式传输：** 内存中的流桥接器会隔离重放载荷。存储事件此前按引用共享，消费者改动一个重放的
  事件，或迟到的订阅者读到发布者仍持有的一个事件，都会改变同一运行的其他所有消费者看到的内容；
  `publish` 现在深拷贝载荷，每个订阅者收到自己的副本，而控制哨兵仍按身份比较、从不复制。
  ([#7644])

- **开发：** `scripts/dev_multi_instance.sh logs all` 现在除两个 Gateway 日志外也会输出
  nginx 日志；此前它只输出 Gateway 日志，与不带参数的 `logs` 相同。`logs nginx` 与
  `logs all` 还会包含 `nginx.log`（nginx 启动命令自身的输出），此前没有任何选项会输出它。
  ([#7723])


- **记忆：** `GET /api/memory/config` 与 `/api/memory/status` 现在会把 `backend_config`
  中的凭据值（`api_key`、token、密码、`Authorization` 请求头，任意层级）遮蔽为 `***`。
  此前它们按加载结果原样返回配置，而 `$VAR` 引用此时已被解析，因此 DeerMem 提取模型的密钥
  或 Honcho 的 `api_key` 会以明文返回给所有拥有 `memory:read` 的调用方；在默认关闭授权时，
  这就是所有已登录用户。非机密配置项、`api_key_env` 变量名和未设置的值保持不变。([#7665])

- **网关：** `GET /threads/{thread_id}/token-usage` 现在在工作线程里解析实时配置。
  此前 `build_context_usage` 直接内联调用该访问器，而 `get_app_config()` 每次调用都会重新校验
  ——它先对整个 `config.yaml` 取摘要，再对 `extensions_config.json` 做同样的事——所以在有人打开
  会话视图前刚好改了配置，就会让运行、消息流与其他线程共用的网关事件循环整段停顿。响应内容不变。([#7727])


- **社区工具：** 共享 SSRF 防护对畸形 URL 现在返回文档写明的 `Error: ...` 拒绝，而不是抛出
  `ValueError`。`validate_public_http_url` 与 `validate_delegated_backend_url` 此前不加保护地
  调用 `urlparse()`，因此被它拒绝的 authority（例如 `http://[::1/api` 中不匹配的 IPv6 方括号）
  会直接抛给调用方：表现为个人 MCP 路由的未处理 500，以及 crawl4ai 与 fastCRW 的 `web_fetch`
  工具返回的通用异常文本。两个校验器现在都会在协议检查与内网地址逃生通道之前拒绝任何畸形
  authority，包括 userinfo 中的裸方括号——RFC 3986 禁止它，而各 Python 版本对此行为不一。
  这是一次 fail-closed 的契约修复外加版本差异加固：通过格式合法的 URL 可达的任何主机都不会
  因此被拦截。([#8079])



- **线程：** 内存模式下并发创建同一线程保持幂等。幂等读与初始写入此前没有串行化，两个针对同一
  `thread_id` 的并发 `create_thread` 请求可能都通过存在性检查，内存存储的最后一次写入获胜，让
  一位调用者拿到被另一位静默替换掉的线程；同进程的创建现在在线程的生命周期锁下运行，覆盖初始
  检查点与分离运行元数据的设置，而跨 worker 的 SQL 竞态仍走 `IntegrityError` 和解路径。([#7691])

- **子智能体：** 租约恢复现在能触及暂停中的持久批次里的条目。worker 在其批次暂停期间死掉的尝试
  会让过期的租约永远保留，因为恢复只扫描 `queued` 和 `running` 批次，该条目既不会被释放也不会
  终止；恢复现在也会锁定持有过期租约的暂停批次并恢复那些尝试，而新工作仍等待显式恢复。([#7686])

- **智能体：** 深层嵌套 JSON 的工具结果不再破坏整个轮次。`json.loads` 超出 Python 嵌套上限会抛出
  `RecursionError`，而工具结果元数据中间件只捕获
  `json.JSONDecodeError`/`ValueError`，这样的结果因此逃出中间件；受限深度的解析现在被视为不可
  解析——结果保留未知错误元数据、不再从其原始文本推断错误类别——运行继续。([#7679])

- **运行时：** 运行事件中的非有限浮点序列化为 `null`，而不是同时破坏两条展示路径。
  `serialize_lc_object` 此前放行 `NaN`/`inf`/`-inf`，于是解析 `json.loads("1e400")`（得到 `inf`）
  的工具、一条 `-inf` logprob 或除零比值都会发出裸的 `NaN`/`Infinity` SSE 记号，`langgraph-sdk`/
  useStream 解码器拒绝它们，打断实时流，REST 对话读取也会在 Starlette 的 `allow_nan=False`
  `JSONResponse` 里抛错变成 HTTP 500。消息的 `response_metadata` 这类嵌套值同样会被归一化；持久
  化的检查点状态从不经过这个序列化器。([#7670])

- **上传：** 上传转换现在在解析 worker 内部解析其 PDF 转换器设置，而不是在事件循环上。
  `_get_pdf_converter()` 会读配置、统计并对文件做哈希，而它在解析被卸载之前运行在服务循环上，一次
  冷配置读取就可能阻塞循环；该解析现在与解析一起在同一个被排空的 worker 线程中运行，每次调用
  都如此，包括缓存命中。([#7642])

- **渠道：** Discord 和微信现在原子地发布其 JSON 状态。Discord 的对话映射存储与微信的
  `get_updates_buf` 游标此前用直接的 `write_text` 写入，写入中途崩溃可能留下空文件或截断文件并在
  下次启动时被加载；二者现在都通过 `publish_bytes_atomically` 先带 fsync 暂存字节再改名，它还会
  重新套用既有文件的权限位。([#7595])

- **技能：** 技能创建器打包器在以 `python scripts/package_skill.py <skill-folder>` 直接调用时可以
  工作。其带包限定的 `from scripts.quick_validate import validate_skill` 只有在模块被导入时才能
  解析，因此直接调用会在打包开始前以 `ModuleNotFoundError` 失败；现在当脚本不带包运行时，该导入
  会回退到同目录的模块，且用法文本指向真实的脚本路径。([#6938])

- **浏览器：** 浏览器出口的 DNS 查询现在运行在专用的八 worker 执行器上，而不是浏览器循环的默认
  执行器。超时的同步解析器会让线程继续运行，而在共享默认执行器上这类卡住的调用可能挤掉循环的
  其他工作；现在用一个有界的许可集，在所有 worker 都忙时以 host-unreachable 快速失败新的查询，
  许可由执行器回调释放，即使循环已关闭也会释放。([#6301])

- **记忆：** 超大的用户/历史摘要现在按配置的 token 预算裁剪，方式是对每个组装出的候选——前缀、
  省略标记、分隔符和受保护的 Facts 块——逐个计数，而不是按平均字符/token 比例估算切点。估算无法
  约束注入结果，因为平均密度约束不了前缀的开销，BPE token 计数也不单调，混合语言的摘要可能超出
  预算；现在只保留计数后确实放得下的前缀（不一定是最长的），保底事实的额度不变。([#7709])

- **知识：** WeKnora provider 现在以每批四个并发请求的方式批量加载其逐文档授权检查，而不是
  一个一个来，并带上以当前检索为范围的缓存，因此对一组选定文档的检索不再为每个文档付出一次串行
  往返。批次在失败或取消时会先清空在途请求再让错误传播，命中顺序与“先校验后检索”的闸门不变，
  不同租户中相同的原生 id 仍分别重新校验。([#7707])

- **记忆：** 在 Honcho 记忆后端恢复对话不再重复存储其历史。`add()` 此前来什么追加什么，而检查点
  恢复会重放完整消息列表，于是每次恢复都重新存储同一对话；被捕获的消息现在带有确定性的
  `deerflow_source_id`，每批在追加前先检查已存储的身份，进程内用会话级锁串行化查找与追加，而对
  同一来源消息的编辑仍作为新条目存储。([#7687])

- **浏览器：** 关闭活跃登录弹窗不再丢弃浏览会话。`_ensure_page` 此前把被关闭的活跃页当作已死的
  会话并重新启动一个全新上下文，丢掉刚完成的登录所建立的 cookie 与存储；现在它会复用仍存活的
  标签页，或在同一上下文中打开新页面，在未通过 CDP 附加时将其带到前台，并且只在上下文确实必须
  被替换时才重新绑定请求守卫与页面监听器。([#7674])

- **运行时：** 运行准入不再让无关的心跳续期与其他准入排在它后面。RunManager 的全局注册表锁
  此前横跨 Store I/O，于是一个对话的运行创建等待慢数据库时，也会拖慢所有其他对话的心跳与准入；
  创建、替换与装配发布现在按对话串行，心跳改为读取一份简短的注册表快照而不获取对话闸门，预分配
  运行 ID 的读取者通过 pending-ID 映射加入该对话的闸门。([#7664])

- **MCP：** Gateway 关闭时会在其依赖关闭之前排空 MCP 任务服务的后台补偿任务。轮询器此前直接
  停止并把在途的补偿工作留在拆卸过程中运行，可能被中途切断；`stop()` 现在会等待这些任务直到关闭
  截止时间，调用方被取消时仍继续排空，并在截止时间到期时记录还剩多少补偿任务。([#7662])

- **Telegram：** 群聊中对机器人消息的回复会留在同一会话内。流式更新、最终编辑和兜底发送此前都
  不记录每条发出的 Telegram 消息属于哪个 DeerFlow 对话，成员回复机器人消息就会开启一条新对话；
  现在每条发送路径都会登记回复对话映射（`_remember_reply_thread`），之后的 `/new` 仍然获胜，映射
  故障在每条流式回答中只记录一次，并在下一条更新时重试，而不是重发可见的回复。([#7654])

- **Artifact：** 保存 artifact 修订会在已保存内容发布之前取消在途的内容读取。在保存之前或期间
  发起的预览或完整读取可能在之后带着旧字节返回，覆盖编辑器中刚保存的修订；保存现在会先取消该
  artifact 查询，且内容请求携带 `AbortSignal`，被取消的读取会真正停下。([#7650])

- **技能：** 技能包摘要采集在没有 `dir_fd`/`O_NOFOLLOW` 的主机（Windows）上也能工作。
  `capture_package` 在那里会抛出 `UNSUPPORTED_ASSET`，于是 `SkillMutationRuntime.state` 回退到
  `"unsupported-" + uuid4().hex`；这个随机摘要在每次调用间都不同，`repository.observe()` 会为未
  被改动的包记下一次变更，`mutation_seq` 持续增长而 ABA 检测永远匹配不上。非 POSIX 主机现在用
  `scandir` + `lstat` 遍历树，打开前重新检查每个路径分量并比较打开前后的 stat；POSIX 的描述符
  遍历不变。([#7583])

### 安全

- **沙箱：** 受限 AIO 沙箱的出口代理现在拒绝可能让请求绕过其策略的畸形分帧。Latin-1 上标字符或过长的
  `Content-Length` 此前会使处理程序崩溃而不是返回 400；请求行中的裸 LF/CR、块扩展或尾块能把第二个请求夹
  带过单请求规则；重复的 TLS SNI 扩展或重复的 `host_name` 会让解析器碰巧保留的那一个条目决定允许列表检查；
  IPv4 字面量的十六进制、十进制、八进制、简写、WHATWG 与 Unicode-IDNA 写法能绕过 IP 字面量封锁；
  而 authority 解析器会接受 userinfo、路径后缀以及被改写为默认端口的 `:0` 端口。`Content-Length` 与块大
  小现在按严格 ASCII 校验，请求行与尾块遵循 RFC 9110、分帧头作为尾块出现即被拒绝，SNI 解析在遇到重复、
  空白与 IP 字面量时失败关闭，非标准 IPv4 筛查镜像 `url_safety.py` 的行为而 sidecar 仍仅用标准库，
  authority 解析只接受严格的 RFC 3986 `host[:port]`。([#9884])

- **社区工具：** 构造的 URL 无法再利用 Python 的 RFC 3986 解析器与浏览器及受托 fetch 服务所用的 WHATWG
  解析器之间的差异，绕过 `deerflow.community.url_safety` 中共享的 SSRF 防护。`_parse_url()` 现在拒绝
  ASCII 控制字符（CPython 会静默剥离 tab、CR 与 LF，导致 `http://loc\talhost/` 的切分方式不同）、
  authority 中的反斜杠（WHATWG 把 `\` 视为路径分隔符，因此 `http://169.254.169.254\@8.8.8.8/` 会直接连到
  元数据地址）、多个 `@` 分隔符、空白字符、userinfo 中的裸方括号、百分号编码的主机名与 IPv6 zone ID，
  并对端口进行校验，非 ASCII 或超出范围的数字一律按失败处理。`_normalize_hostname()` 应用完整的 UTS #46
  重映射与 IDNA2008 编码，因此全角数字、软连字符、零宽字符与带圈数字不再能规范化成环回或元数据字面量，
  而合法的国际化域名仍经 Punycode A-label 解析。`safe_public_result_url()` 现在与其他校验器一样经由同一
  条严格解析路径。([#9801])

- **社区工具：** SSRF 防护中依托 DNS 的那一半此前会接受那些只有 DNS 之前的筛查才能识别为受阻的主机拼写。
  `resolve_public_addresses()`——支撑 `validate_public_http_url`、`validate_delegated_backend_url`、
  个人 MCP 固定 transport 与浏览器出口——此前不应用 `_is_public_url_host()` 已经使用的任何主机名与字面量
  规范化，因此 `*.localhost` 子域、`127。0。0。1` 这类 Unicode IDNA 句点写法，以及非规范 IPv4 字面量（`0x7f000001`、
  `2130706433`、`0177.0.0.1`、`127.1`）会落进 DNS，只要查到公网记录就被接受，而客户端随后连接的却是回环、
  私有或元数据目标。共享的 `_normalize_hostname()`、`_is_blocked_hostname()` 与 `_embedded_ipv4()` 辅助
  函数现在为每个入口提供同一事实来源：受阻名称与非规范字面量在任何查询之前即被拒绝，
  `_decode_result_ipv4()` 拒绝 Python 的 `int()` 会解析的下划线、加号与全角数字写法，
  而 IPv6 中内嵌的 IPv4（映射、6to4、NAT64 `64:ff9b::/96`、IPv4 兼容）则在 `is_blocked_address()` 中为每
  个调用方筛查。([#9717])

- **MCP：** 挂载的沙箱此前能借 stdio MCP 临时目录准备触及宿主目录。沙箱拥有线程工作区，可以把 `.mcp` 或
  `.mcp/tmp` 替换为符号链接；`_prepare_stdio_workspace` 与 `_prepare_stdio_connection` 随后会创建链接目
  标并以 `0o700` chmod，再把它作为 `TMPDIR`/`TMP`/`TEMP` 导出给 stdio 子进程，而工作区辅助函数会吞掉
  `OSError` 并保留该路径。`deerflow/mcp/stdio_workspace.py` 中新增的 `ensure_stdio_tmp_dir` 会以
  `O_NOFOLLOW | O_DIRECTORY` 相对上一级目录描述符逐级创建目录，并经由持有的描述符 chmod——没有 `dir_fd`
  的宿主（Windows）按路径拒绝链接与 junction——要求解析出的目录留在工作区之内，并在链接被拒绝、
  任一层级是文件或 `mkdir`/`chmod` 失败时抛出异常，而不是记录日志后继续。准备之后才换入的链接仍是一个检
  查与使用之间的窗口。([#9723])

- **提示词注入：** 被不可见或形近字符藏匿的拦截标签不再能穿过不受信任标签过滤器。
  `neutralize_untrusted_tags()`——用户输入、工具结果与子智能体快照共享的过滤器——此前精确匹配拦截标签与
  `--- BEGIN/END USER INPUT ---` 标记，因此名称中夹带零宽空格的标签（`<sys\u200btem>`）、
  使用全角尖括号的标签（`＜system＞`），或是小写或以零宽字符填充的边界标记，都会未经转义地到达模型并可能
  冒充框架指令。该模式现在接受括号之内与标签字母之间的不可见字符（零宽与方向性标记、词连接符、BOM），
  并把形近括号转义为数字实体；边界标记现在不区分大小写地匹配，
  并照旧改写为 `[BEGIN USER INPUT]`/`[END USER INPUT]`。不带拦截标签名称的全角括号或不可见字符保持原样，
  标签名称内的全角字母也仍不匹配。([#9523])

- **子智能体：** 子智能体批次文件验收现在以所有者的实时主体授权，而不是提交时记录的声明。针对
  `file:` 准则的完成后检查此前从批次的 `execution_spec` 快照构建其沙箱授权，因此批次服务已剥离
  的——或运行中途发生变化的——OAuth 或 ABAC 属性仍可能授权 `sandbox:execute`，并且在条目运行期间
  被停用或降级的所有者仍可能获得沙箱租约并读取工作区文件。该检查现在在授权或发放租约之前解析实
  时主体，拒绝与批次所有者不匹配的主体，且运行中途的撤销会使检查被拒绝：已完成的条目保留其结果
  而没有验收判定，该拒绝会与普通检查器失败分开记录。([#9313])

- **沙箱：** bash 审计会阻止通过管道将命令送入 `sh`、`bash`、`dash`、`ksh` 或 `zsh` 执行。
  检查可识别 `/bin/sh` 等绝对路径、`|&` 以及由 `env`、`command`、`exec` 或 `VAR=value` 赋值
  包装的命令。`_classify_command` 会处理引号、转义和 heredoc 正文，跟踪经过命令组、命令替换
  或进程替换的管道输入，重新检查 `eval` 与 `-c` 字符串，并解析 zsh 前置命令修饰符、`emulate`
  和标准输入重定向。`| shellcheck` 或 `| sha256sum` 等名称相似的命令仍可通过，长输入的扫描
  耗时仍随输入长度线性增长。([#9492])

- **Provisioner：** Provisioner 创建的 Kubernetes Pod 中的沙箱容器不再能重新获取特权。它运行不
  受信任的模型生成代码，但此前创建时带有 `allowPrivilegeEscalation: true` 且没有 `capabilities`
  块，因此继承了 CRI 运行时的默认能力集——包括本地 Docker 后端刻意移除的 `NET_RAW`、`MKNOD`、
  `SYS_CHROOT`、`SETPCAP` 与 `SETFCAP`——沙箱内命令可以通过 setuid 二进制文件或文件能力重新提
  权，使其成为自身 Pod 中限制最少的容器。现在它设置 `allowPrivilegeEscalation: false`，并丢弃除
  与本地 Docker 后端相同的五能力兼容集之外的全部能力：`CHOWN`、`SETUID` 与 `SETGID` 用于 AIO
  镜像的 root 入口点及其向运行时用户的交接，`FOWNER` 用于 AIO 1.11.x 的 `chmod /run/user/1000`，
  `DAC_OVERRIDE` 用于 root nginx master 写入 gem 属主的日志文件。由于 `NET_BIND_SERVICE` 被丢
  弃，低于 1024 的 `SANDBOX_CONTAINER_PORT`（Helm `provisioner.sandboxPort`）会让 provisioner
  设置安全的 `net.ipv4.ip_unprivileged_port_start=0` Pod sysctl，集群必须允许该 sysctl（自
  Kubernetes 1.22 起在 kubelet 安全列表中）；1024 及以上的端口不设置 sysctl。容器仍以 root 启
  动，Pod 也未设置 `seccompProfile`，因此这是收窄而非移除容器的特权；已存在的 Pod 在升级后的
  provisioner 下重建之前保持其原始 spec。文档见 `docs/guide/sandbox.md`。([#9358])

- **网关：** 编辑重放期间的 `@` 提及扫描不再运行可能在构造消息上拖住请求的正则。两个扫描器
  ——`worker_reference_edits.py` 中的 worker 提及跨度与 `routers/thread_runs.py` 中的技能/扩展
  标签——此前都用一个后行断言备选加上 `@` 之前一串贪婪的 Markdown 强调标记来定位每个候选，而
  这一串标记可以从每个位置重新匹配，因此一条为重跑而编辑、携带长串 `*`、`_`、`~` 或反引号字符
  的消息会使扫描变成平方级，同时 `re` 持有 GIL；回归测试从 1,024 个标记起固定线性增长，并在
  4096 个标记的输入上限定前向读取。扫描现在用前向搜索找到每个 `@` 并检查紧邻其前的标记，二者
  从不重叠，因此查找候选是线性的；标签边界规则、最长标签选择、worker 跨度偏移与重叠处理保持不
  变，并经一次差分校验确认：在 55,987 个边界用例与 30,000 条生成消息上与旧扫描器的结果一致。([#9390])

- **记忆：** 来自远程记忆 backend 的召回文本在注入 lead 智能体的 `<memory>` 块之前会进行 HTML
  转义。DeerMem 会转义它在那里渲染的事实与摘要，但 mem0、OpenViking 与 Honcho backend 会原样
  注入其 `get_context` 输出，因此含有标记的存储值——例如 `</memory>`——会以原始形式到达该块，
  并可能闭合它或伪造其他框架标签。三者现在都用 `html.escape(value, quote=False)` 转义 `<`、`>` 与
  `&`：mem0 在注入预算计算之前转义每个条目，因此计数的长度就是注入的长度；OpenViking 在
  `_format_documents` 中同时转义内容与类别；Honcho 先截断到 `max_injection_chars` 再转义，因此
  不会有被转义的实体被切开（转义后的字符串可能略微超出上限）。`MemoryManager.get_context` 的
  docstring 现在说明了每个 backend（包括第三方）的转义要求。只有配置了远程 backend 的部署受
  影响；默认的 DeerMem 此前已转义。([#9293])

- **智能体：** 重用中间件提示名称的不受信任调用方消息可能绕过 computer-use 输入边界。
  `ComputerObservationMiddleware` 此前在检查 Gateway 的 `untrusted_input` 标记之前就跳过任何名
  为 `progress_hint`、`loop_warning` 或 `budget_warning` 的消息，因此携带这些名称之一的调用方消
  息会让先前的屏幕观察保持存活而不是将其结束。这三个名称属于仅存在于请求内的提示，由
  ToolProgress、LoopDetection 与 TokenBudget 追加到单次模型调用；它们现在集中到
  `deerflow.utils.messages` 中，作为 `SYNTHETIC_HINT_MESSAGE_NAMES` 与
  `is_synthetic_hint_message()`：只有当消息既不带真值的 `untrusted_input` 标记、也不带框架化的
  `original_user_content` 字符串时，提示名称才豁免该消息。Gateway 的输入边界镜像共享该辅助函
  数，因此重用提示名称的外部调用方消息会被标记为不受信任并仍被净化。同一分类修复了两个相关的误
  判：`<project>` 上下文块重新锚定到当前用户轮次而不是尾随提示，且斜杠技能激活不再在带有该提醒
  的模型调用上丢弃活跃技能提醒。([#9327])

- **Vercel 部署：** 公开的 `vercel-deploy` 技能会把项目的环境文件上传到 Vercel 的可认领部署端点：`scripts/deploy.sh` 打包项目时只排除
  `node_modules` 与 `.git`，因此每个 `.env`、`.env.local` 与嵌套的 `.env`——值也在内——都进入了 tarball，藏在一个任何人都能认领的预览 URL 之后。目录部署现
  在会先暂存一份临时副本，额外排除任意深度下名为 `.env` 或 `.env.*` 的内容（包括 `.env/` 虚拟环境目录），并取消设置 `TAR_OPTIONS`，使 GNU tar 无法绕过排除规则；脚本会在
  stderr 上列出被跳过的文件，当任一条目匹配时，预构建的 `.tgz` 会被列出并拒绝。静态 HTML 重命名现在只触碰暂存副本，不再触碰项目本身。([#9246])

- **中间件：** 线程 outputs 从 Gateway 宿主机挂载的沙箱，可以让 Gateway 把工具输出写进其可写的任意宿主目录：
  `ToolOutputBudgetMiddleware._externalize` 此前按路径创建并写入 `.tool-results` 存储目录，因此沙箱在那里布置的符号链接会被跟随；blob 恢复同样可能被经由链
  接的 `outputs` 根或在检查之后换入的链接所劫持。现在写入经由以 `O_DIRECTORY | O_NOFOLLOW` 打开的 `_StorageDir` 句柄进行，文件的创建、替换、读取与删除都相对于该描述
  符完成，因此在检查之前或之后布置的链接都无法重定向它们；被拒绝的链接使工具结果保持内联；恢复在不解析链接的情况下保持锚定；在输出名处布置的命名管道会被替换掉，而不是阻塞读取。([#9174])

- **鉴权：** 在 `authorization.enabled: true` 时，`config.yaml` 中的 RBAC 编辑在重新加载后可能仍让旧的路由权限与可分配角色列表继续生效：Gateway 的
  `_get_cached_route_provider` 快速路径只比较 `id(config)`，两次重新加载之间若没有发生路由检查，新的 `AuthorizationConfig`
  可能落到被释放对象原来的地址上，于是按身份匹配返回的是为旧角色构建的 provider——在 400 次试验中测得 18 次过期。缓存现在存储配置对象并用 `is` 比较，把 config、signature 与
  provider 发布为一个不可变的 `_RouteProviderEntry`，由事件循环与 `asyncio.to_thread` 调用方共享；刷新也不再在解析之前清空缓存，
  因此路由权限与可分配角色列表会跟随重新加载后的配置。([#9186])

- **浏览器：** 浏览器工具结果不再把伪造的框架标签传给模型。agentic 浏览器工具返回的是由所访问页面控制的文本——每个页面状态结果都携带页面 URL、标题与可交互元素名称，`browser_get_text`
  返回可见文本——但 `ToolResultSanitizationMiddleware` 按名称选择工具，其 `_REMOTE_CONTENT_TOOL_NAMES` 集合一直没有纳入这些工具，
  因此页面标题或按钮标签可以把原始的 `<system-reminder>` 块或 `--- END USER INPUT ---` 标记当作看似框架数据的内容带进模型上下文，而来自 `web_fetch`
  的同样文本会被转义。`browser_navigate`、`browser_snapshot`、`browser_click`、`browser_type`、`browser_back` 与
  `browser_get_text` 现在接受同样的净化处理：框架标签做 HTML 转义，用户输入标记变为 `[BEGIN USER INPUT]` / `[END USER INPUT]`；元素 ref、操作行、
  截图 artifact 与 `browser_view` 保持原样。`browser_screenshot` 与 `browser_close` 只返回固定的 DeerFlow 文本，继续豁免；
  另有一项覆盖测试要求每个浏览器工具要么列入清单、要么作为仅固定文本工具豁免。([#9169])

- **Provisioner：** Kubernetes provisioner 创建的沙箱 Pod 不再获得命名空间的默认 ServiceAccount 令牌或 service-link 环境变量。
  `_build_pod` 构建 `V1PodSpec` 时未设置 `automountServiceAccountToken` 或 `enableServiceLinks`，因此 service account
  准入控制器把 `default` ServiceAccount 令牌——它仍能以 `system:authenticated` 身份通过认证——挂载进每个沙箱容器，kubelet 还把同命名空间的 Service
  名称、ClusterIP 与端口注入为环境变量，运行在其中的模型生成代码全部可读。`_build_pod` 现在在 Pod 层级把 `automount_service_account_token` 与
  `enable_service_links` 设为 `False`，覆盖沙箱容器、init 容器与 sidecar，同时保留 `default` ServiceAccount，使其
  `imagePullSecrets` 仍然生效；该加固是无条件的，没有对应的 Helm 值或环境开关。DNS 解析以及 `kubernetes` master Service 的
  `KUBERNETES_SERVICE_HOST` / `KUBERNETES_SERVICE_PORT` 变量保持不变；已存在的 Pod 在升级后的 provisioner 下重建之前，继续保留其原始 spec。
  ([#9162])

- **中间件：** PII 脱敏的信用卡检测器现在能识别按印制格式书写的 American Express 与 Diners Club 卡号。此前模式只匹配四组四位数字或一串无分隔符的 13-19
  位数字，因此带空格或连字符、通过 Luhn 校验的 4-6-5 格式 Amex 卡号 (`3782 822463 10005`) 或 4-6-4 格式 Diners Club 卡号
  (`3056 930902 5904`) 会未经脱敏就到达模型，而不带分隔符的同一串数字此前已能被替换。`_CREDIT_CARD_PATTERN` 新增 `\d{4}[ -]\d{6}[ -]\d{4,5}`
  备选分支，接受与 4-4-4-4 形式相同的分隔符；Luhn 校验仍然起决定作用，因此 Luhn 无效的分组保持原样。([#9156])

- **网关：** 只有管理员能 bootstrap 共享的默认智能体。设置了 `is_bootstrap` 且 run context 中没有
  `agent_name` 的运行会绑定 `setup_agent` 工具，该工具写入共享的 `{base_dir}/SOUL.md`，而
  `load_agent_soul(None)` 把该文件渲染进每个用户默认智能体 system prompt 的 `<soul>` 块——运行准入
  此前接受任何调用者的 `is_bootstrap`，因此任何已登录用户都能替换全部署范围的人设，而仅在
  `config.configurable` 中发送的名称仍会到达写入，因为 `setup_agent` 只读 run context。准入现在在创建
  运行之前返回 `403`，除非调用者通过 `is_admin_user`——个人访问 token 在此处从不算作管理员——而 IM
  渠道或调度器等内部调用者按其代表的所有者判定，没有已解析所有者的内部调用者被拒绝。该检查从 run
  context 读取 `agent_name`，与工具读取的位置相同。关闭认证时唯一用户即管理员，因此 web UI 与渠道
  `/bootstrap` 命令仍然可用，而在 run context 中命名自定义智能体的运行不受影响。([#9011])

- **网关：** `/api/input-polish` 现在会强制执行模型授权。此前任何已认证的调用方都能调用该端点，基于
  `input_polish.model_name`（未设置时为部署的默认模型）获得一次 LLM 改写，即使模型授权拒绝了该用户使用该
  模型，因此润色路由绕过了其他模型相关端点都执行的按模型 `model:use` 策略。现在该路由会在处理请求之前解析
  调用方并运行共享的 `authorize_model_use` 检查——尊重内部调用方豁免，并通过 `asyncio.to_thread` 在事件
  循环之外执行；被拒绝时返回 HTTP 403。`docs/guide/knowledge-retrieval.md` 指导运维者配置一个目标角色有权
  使用的润色模型。([#8864])

- **沙箱：** `write_file` 与 `str_replace` 不再能修改远程沙箱 provider 上的 `/mnt/skills`，挂载的技能
  文件本身也失去写权限位。技能路径的只读闸门此前只在本地沙箱的 `validate_local_tool_path` 内生效，因此在
  boxd、OpenSandbox 与 veFaaS provider 上，两个工具都接受 `/mnt/skills/...` 下的写入，投影出的文件也保留
  写权限位——智能体（例如通过注入的指令）可以改写 `bash` 或同一沙箱中后续运行会执行的技能内容。现在一个与
  provider 无关的检查会在规范化反斜杠、`..` 段与开头的 `//` 之后，在两个工具及其异步包装中拒绝技能根目录
  与 ACP 工作区根目录，返回被截断的 `Permission denied` 工具错误而不是写入。每个 provider 还会在投影技能后
  去除写权限位（`chmod -R a-w`；boxd 额外把该目录树 chown 为 root，并只对正被替换的路径解锁），因此 shell
  写入也会失败；lead-agent 与技能索引提示词声明技能是只读的运行时资产，并指引直接修改走
  `skill_manage`。([#8589])

- **沙箱：** Provisioner API 密钥现在在共享密钥两侧都会被去除空白并抹除。从文件型 Kubernetes Secret 挂载的
  `PROVISIONER_API_KEY` 会保留其末尾换行符；Gateway 此前把原始值作为 `X-API-Key` 请求头发送，`requests` 在
  发送前以引用了完整密钥的 `InvalidHeader` 消息拒绝该请求，而该消息又被记入日志并重新抛入模型可见的工具错误
  字符串，把机密泄漏进日志与工具结果。Provisioner 侧则比较原始环境变量值，因此被尾随空格污染的密钥会对每个
  `/api/*` 请求返回 401。现在两侧在比较前都会去除首尾空白；Gateway 会从全部六个 provisioner 错误路径中抹除
  所配置的密钥——原文与 repr 转义两种写法——并以 `from None` 重新抛出，使未抹除的传输异常无法残留在异常原因
  链中；健康检查只报告操作与状态码，不再附加可能回显请求头的上游响应体。后续一次变更进一步加固了这一点：Provisioner 错误文本现在会一次性清洗密钥的所有拼写——在原有原文与 repr
  转义拼写之外，新增 JSON 转义（含 `\/`）、HTML 转义、任意十六进制大小写的百分号编码以及 `\uXXXX` Unicode 转义拼写，且脱敏标记自身永不被匹配；同时 Provisioner
  请求设置 `allow_redirects=False`，请求不再可能把 `X-API-Key` 请求头转发给重定向目标。([#8651], [#9360])

- **沙箱：** 出口代理现在会检查 IPv6 写法中所携带的 IPv4 目标地址，而不是轻信外层地址。NAT64（`64:ff9b::/96`）、
  IPv4 映射、IPv4 转译与 IPv4 兼容等形式都会报告 `is_global`，因此受限沙箱可以把 `169.254.169.254` 写成
  `64:ff9b::a9fe:a9fe` 或 `::ffff:169.254.169.254`，从而触达地址检查本会拒绝的环回、私有与云元数据地址。
  sidecar 现在会解包内嵌的 IPv4 并据此判断；公共 IPv4 目标的 NAT64 写法保持可达，而 RFC 8215 本地使用转换前缀
  （`64:ff9b:1::/48`）会被显式拒绝，不再依赖解释器的分类结果。
  ([#8617])

- **子智能体：** 每条本地沙箱文件验收标准都会在解析该标准的路径或探测文件元数据之前，先完成 `sandbox:execute` 授权。
  此前只有 JSON 和 CSV 检查会提前设卡，因此其他文件标准在权限被撤销后仍能泄露某个文件是否存在及其大小；现在被拒绝时
  返回 `UNVERIFIED`，不透露存在性与大小。`task` 与 `batch_task` 入口在拥有该运行的事件循环上做出准入判定
  （`check_acceptance_criteria_async`），并把判定带入卸载后的检查清单，因此必须在运行中的事件循环上构造的授权
  提供方仍可正常工作。
  ([#8595])

- **社区工具：** Browserless 的 `web_fetch` 与 `web_capture` 工具会在其返回或记录的每一条错误中抹除所配置的查询令牌。
  客户端以 `token` 查询参数发送该令牌，因此 httpx 失败会渲染出完整请求 URL，非 200 响应体也可能将其回显——原始密钥
  会以原文和 URL 编码两种形式进入模型的工具结果与 Gateway 日志。`X-Response-Status` 请求头的值同样会被抹除，且
  `X-Response-Code` 仅在其为合法的三位数状态码时才被接受。
  ([#8591])

- **图片生成：** 技能会在抓取之前校验提供方给出的下载 URL。OpenAI 兼容路径此前以默认重定向下载 `data[].url`，因此被
  攻陷的提供方可以把下载指向环回、私有或链路本地服务，或借重定向弹转一个公共 URL；现在下载要求使用端口 443 上的
  HTTPS，主机名为 DNS 名称或公共 IPv4 字面量，并对每一跳重定向（至多五跳）重新校验。发往 Gemini、MiniMax 与
  OpenAI 兼容端点的生成请求只跟随同源 307/308 重定向，并保留方法、请求体与凭证。([#8457])

- **网页抓取：** 托管阅读器（GroundRoute、InfoQuest、Jina、Sofya、SpecStream、Tavily、Unbrowse 以及官方 Exa API）
  在联系阅读器之前先在本地校验目标 URL。格式错误的 URL、内嵌的用户凭证、`localhost` 等本地主机名、已知元数据主机
  以及非公共 IP 字面量会返回工具错误，而不是被交给提供方；被接受的 URL 会按原样送达阅读器，包括编码路径和
  `tag[]=api&tag[]=guides` 这类重复查询参数。([#8447])

- **视频生成：** 生成的视频只通过端口 443 上的 HTTPS、从提供方主机允许列表下载，并在首个请求之前和每次重定向之后
  （至多五跳）进行校验。该技能此前在启用重定向的情况下抓取提供方给出的 URL，因此构造的下载 URL 或重定向链可以把
  抓取指向任意主机，且 Gemini 的 `x-goog-api-key` 会随请求发往每个重定向目标；现在该密钥只发送给 Gemini API 主机，
  并在下载转入存储时丢弃。部署在其他 CDN 之后的 MiniMax 可设置 `MINIMAX_VIDEO_DOWNLOAD_HOSTS` 来添加受信任的
  文件主机。([#8446])

- **技能：** 包内文本无论文件名如何都会接受审查。安装审查此前只读取 `scripts/` 下的代码文件与支持文件，以及已知的
  提示词输入后缀，因此归档可以在其他任意目录下用文本文件携带指令或机密，未经审查就到达模型或解释器。现在审查预算内的
  每个完整 UTF-8 文本文件都会被扫描；文本命中机密或隐藏敏感规则的文件会在任何模型审查之前使安装失败；文件中任意位置的
  NUL 字节会将其标记为二进制（长文本前缀之后的标记不再能掩盖它）；超出审查预算的文本会使扫描失败，而不是被跳过。
  ([#8445])

- **沙箱：** 不可读的配置不再能绕过 RBAC 沙箱门禁。`safe_app_config()` 此前会吞掉任何配置读取失败并返回 `None`，
  而 `authorize_sandbox_execution` 将其与 `authorization.enabled: false` 同等对待，因此一旦启用了授权的配置在运行时
  变得不可读，`sandbox:execute` 检查就会静默退化为空操作，无需策略决策即放行执行。现在 `None` 仅保留给从未加载过
  启用授权配置的进程；在此之后，读取失败会抛出 `SandboxAuthorizationError` 并拒绝该调用——无条件地默认关闭
  （fail closed），因为不可用策略自身的 `fail_closed` 取值不足以被信任用来放行。工件归档路由会将该失败映射为 `503`，
  而不是暴露配置错误文本，日志中只保留异常类型。
  ([#8185])

- **网关：** 运行输入中的 `todos` 与 `goal` 不再接受服务端持有的消息元数据。边界剥离此前只覆盖 `input.messages`，
  因此 `POST /runs` 或 `POST /threads/{thread_id}/runs` 的外部调用者可以借类消息的 todo 与 goal 条目，把
  `untrusted_input`、`original_user_content`、工件的 `knowledge_sources` 等服务端持有的来源信息带过信任边界、
  送入智能体图。同样的剥离（包括针对跳过护栏标记的 `untrusted_input` 盖章）现在也作用于规范化后的 todos 与 goal；
  非字典的 `additional_kwargs` 会被替换为 `{}`，而不是在剥离中幸存。([#7904])

- **GitHub：** GitHub 触发器上的 `allow_authors` 现在评估引发事件的执行者，而不是 issue 的创建者。`_author_login` 在
  `issues` 和 `pull_request` 事件中返回 issue/PR 的创建者，因此在 `edited`/`labeled`/`reopened` 动作里，允许列表中的
  作者编辑他人的 issue 时会被提及（mention）门禁拦住，而任何其他用户编辑允许列表作者的 issue 时却无需通过该门禁即可
  触发自动化。现在优先使用 webhook 的 `sender.login`，对没有 sender 的载荷仍保留对象作者作为回退。([#7868])

### 文档

- **扩展：** 扩展参考与贡献者指南现在说明了注册 API 的演进方式。harness 扩展参考中新增的
  `Evolving the registration API` 一节承诺在当前兼容窗口内保持十一个 `ExtensionRegistry` 方法稳定，
  并将新的扩展点引向一个带类型化 `lookup_capability` 的小型可选加入能力协议，而不是新增基线方法；
  提案需说明注册与拒绝语义、生命周期假设，以及首个导出该能力的版本。可选能力一节新增了一个受保护导入的示
  例——仅当契约导出它时才注册文档转换器——并解释 `@extension(api=...)` 与包元数据声明的是支持所需行为的最
  老版本，而不是引入某个可选能力的版本；`knowledge_provider` 与 `workspace_search` 加入方法表，
  契约 docstring 现在把该标记称为一个最低版本——其默认值用于保护子类，而非独立注册表。([#9727])

- **网站：** 网站部署文档现在与发布实际上线的方式一致。`docs/guide/deployment.md`、`website-deploy.yml`
  workflow 注释与 `scripts/deploy_website.py` docstring 不再把 `website-production` 环境描述为等待必需的
  审核人：匹配 workflow push 过滤器的已合并变更会先进入 staging 再进入 production，无需人工批准，
  且 GitHub 只保留最新的等待运行。指南说明了剩余风险——任何有写权限的人都可以批准 `frontend/**` 或其他被
  过滤路径下的变更，而一旦合并它就会在 deerflow.tech 上与 `GITHUB_OAUTH_TOKEN` 等运行时设置并肩运行，
  因此审查 pull request 是最后一道检查——并解释了如何通过为环境添加必需审核人来恢复人工门禁。
  workflow 行为、CODEOWNERS 规则与脚本逻辑均无变化。([#9782])

- **沙箱：** 新的第三方沙箱 provider 默认采用独立的外部包，而不是新的 `deerflow/community/` 目录。`CONTRIBUTING.md` 说明了这一政策，
  并把 `config.yaml` 中的 `sandbox: {use: "pkg.mod:Class"}` 展示为当前配置外部 provider 的方式；在沙箱控制面稳定之后，外部包计划
  与扩展注册表及 `deer-flow-registry` 集成。后端沙箱、工具与社区贡献者指南现在把自己的 provider 覆盖描述为既有的树内 provider。([#9438])

- **OpenViking：** `docs/OPENVIKING.md` 在既有的“把 OpenViking 用作 DeerFlow 记忆后端”指南旁边，新增了把 DeerFlow 作为 OpenViking
  SuperAgent 运行时来运行的文档。新章节比较两种集成模式，内容涵盖架构、源码与 `uv tool` 安装、环境变量、`ovIsolation: 'config-home'` 隔离、沙箱 workspace
  与媒体挂载、动态 `/model` 与 `/effort` 命令、支持就地取消的轮中转向，以及 provider 故障传播——DeerFlow 内嵌的 `DeerFlowClient` 可以经 OpenViking
  的 stdio 桥服务 IM 通道，而无需启动 Gateway、前端或 nginx 栈。`README.md` 与 `README_zh.md` 已链接到该文档。([#9139])

- **数据分析：** data-analysis 技能现在指示智能体在编写 SQL 之前先阅读用户的数据字典。`skills/public/data-analysis/SKILL.md` 在 `inspect`
  与第一条查询之间新增一个步骤：让智能体在工作簿中找出字典文件或说明表，用 `read_file` 读取它（只查询问题所需的行和列，因为 `inspect` 只显示工作表的前 5 行），把较长的说明用
  `--output-file` 导出为 JSON（控制台输出会把每个单元格截断到 40 字符），把文档化的定义应用到问题所用的表和列，忽略未上传表的条目，并报告任何不一致及它所采用的解释。([#9194])

- **扩展：** 扩展现在遵循提案先行的工作流。新增的 `.github/ISSUE_TEMPLATE/extension-proposal.yml` issue 表单收集用途、功能、与 DeerFlow
  的集成、仓库托管与维护者；`AGENTS.md`、`CONTRIBUTING.md`、`docs/guide/` 下的指南以及
  `docs/full-stack-plugins.md` 描述了该工作流，以及面向组织托管扩展可用的仓库、CI 与发布支持。`examples/README.md`
  与运维者指南把全部 17 个独立发布的扩展链接到它们各自的仓库与 PyPI 包，安装命令也同步更新。
  表单现在还要求专门的单行 `Repository description`（1–350 字符），自动化 provisioning 工作流会将其逐字
  写入 GitHub 仓库，因此详细的 `Description and use case` 叙述不再被截断用作仓库描述。
  提案表单与贡献者指南现在按 `deer-flow-devops` 与 `deer-flow-registry` 中的实现描述完整生命周期：
  自动开通草案会为 GitHub issue 作者提议 Maintain access，而不再解析自由填写的 maintainer 字段；
  合并之后依次是经过评审的初始化/导入 PR 与一次性的 PyPI Trusted Publisher 设置；
  版本变更 PR 构建候选 wheel，在 required hosts 上完成验证，并在打标签时复用可信的主 CI 证据；
  当匹配的 GitHub Release 与稳定的 PyPI wheel 出现后，DevOps 会开启一份 Registry 注册草案；
  `required_hosts` 接受精确的正式版本、`current-main` 或 `dev:<full SHA>`；Registry CI 会在精确的宿主
  commit 上独立安装已发布的 wheel（经验证的 Extension API 不匹配会报告 `not_applicable`，而不是通过）；
  准入仍是维护者的人工决定，且只回写带证据的 `verified_hosts`；Marketplace 则推荐带有已验证宿主证据的最
  新已注册发布版。Issue 表单的字段 ID、标签、选项与校验保持不变，仅作参考的仓库应填写在用例中而不是仓库
  字段里。([#9117], [#9636], [#9938])

- **veFaaS 沙箱：** 配置参考新增完整的 BytePlus veFaaS 沙箱示例，部署指南的 provider 表格列出
  `VeFaaSSandboxProvider`，且文档中所有 BytePlus veFaaS 链接现在都带有 DeerFlow UTM 参数。
  `backend/docs/CONFIGURATION.md` 展示完整的 `sandbox.vefaas` 配置块——provider 类、region 与 endpoint、
  凭证环境变量、`cpu_milli`/`memory_mb`/`timeout_minutes`、可选的暂停、快照保留与镜像预缓存设置、
  `tos_mount` 与多 Gateway `ownership`——并附指向 provider README 的指引；中英文部署指南的 provider
  对比表新增 veFaaS 行，中文配置文档也补上了此前缺失的 veFaaS 段落。`.env.example`、两份 README、沙箱与
  配置指南、provider README 以及落地页沙箱板块中的产品与文档链接，都追加了 `utm_campaign=deer_flow`
  参数集。([#8719])

- **测试：** 贡献者测试规则现在与模块套件整洁策略保持一致：把回归用例并入所属模块的既有套件，而不是新建一次性的修复
  测试文件；在同一变更中更新或删除被取代的测试；避免使用 `inspect.getsource` 断言——这些内容写入 `AGENTS.md`、
  `backend/AGENTS.md`、`backend/tests/AGENTS.md`，以及 PR 模板中新增的“Test footprint”板块。`CONTRIBUTING.md`、
  后端 `Makefile` 及其 parallel-make 测试现在描述的是 CI 运行的六个按时长均衡的测试分片，而不是四个。
  ([#8361])

- **文档：** 根 README 现在是一份索引：包含简介、快速上手，以及指向 `docs/guide/` 下主题指南的链接；原先把 README
  撑到 393 KB 的参考性文字移入了这些指南。贡献者测试说明移至 `CONTRIBUTING.md`，未被引用的截图和已完成的计划笔记
  被删除，且 `check_agent_guidance.py` 现在强制执行大小预算（README 为 16 KiB，`AGENTS.md` 指南有单文件与单链限额），
  使指南无法再度膨胀。
  ([#8113])

- **文档：** 工具与配置指南以及教程现在会列出每个示例所需的工具名称和 `group` 设置，因此文档中的配置确实暴露了演示
  流程所使用的工具。这些示例由 `backend/tests/test_tool_documentation.py` 加以锁定。([#7922])

- **文档：** 在 `.env.example` 中说明 MiniMax API 主机按区域的选择：中国使用 `https://api.minimaxi.com`（默认值），
  国际版使用 `https://api.minimax.io`，可通过 `MINIMAX_API_HOST` 配置。([#7833])

- **文档：** 将子智能体参考文档（英文版与中文版）中失效的 `pull/5224` 链接，替换为所引用的“工具装配移出事件循环”
  变更的 squash 合并提交永久链接；该 PR 及其对应的 issue 已被删除，两个 URL 之前都返回 404。([#7849])

### 内部

- **子智能体：** 子代理派发现在把可选的应用配置与子代理允许列表从 lead 提示词和任务预检直接透传给注册表，
  而不再针对可选值的各个组合分别分支。被调用方保留其默认值，行为不变——显式的空允许列表仍然拒绝全部子代理——
  且提示词与预检不再需要手工保持同步。([#9816])

- **测试：** 最慢的后端测试套件把大部分墙上时间花在重复搭建环境与等待生产轮询间隔上：
  独立的选项维度被乘成完整的组合，用例启动全新的解释器或 Gateway，测试在真实的租约与宽限期内睡等。
  最慢的 49 个测试文件现在把独立选项两两配对而不是相乘，每个列表都带有注明共享检查点的注释；
  每个套件共享一个进程、schema 或服务器，而崩溃与锁类用例仍各享其用；并在等待时长并非断言本身之处缩短轮
  询间隔与宽限期。这 49 个文件从 2,134 s 降到 1,111 s，最慢的 CI 分片从 9m09s 降到 7m23s；
  `test_batch_owner_restart`、`test_mcp_agent_auth_restart` 与 `test_migration_0069_batch_recovery` 中少
  数选项组合不再端到端运行，每一处都与配对操作所共享的一项拒绝检查绑定。([#10051])

- **CI：** 四 worker 的 CI 布局让时序敏感的测试在负载下失败：一看到数据行显示 `success` 就启动新运行的旧
  版审批辅助函数撞上 409，而使用 150 ms 租约的租约拆除测试在 100 ms 的停顿下过期。`_wait_run_terminal`
  现在在返回之前 join 该运行，租约测试改用 1s 租约并观察 1.5 个租约周期，排队执行预算放宽到 2 秒，
  必须成功的等待获得十秒上限，而预期超时保持原有上限，因此通过的测试在其事件到达时立即返回。
  `ci_test_workers.py` 还会在 worker 结束之后、runner 重新空闲时单独重跑至多五个失败的测试：
  此时通过的测试变为一条“Flaky test”警告，再次失败的测试让 job 失败，而崩溃、收集错误或超过五个失败会跳
  过重试。([#10050])

- **CI：** 后端单元测试 CI 矩阵从八个 runner 缩减为四个，
  每个 runner 通过新的 `backend/scripts/ci_test_workers.py` 按核心数各启动一个 worker，
  且每个 worker 领取整文件切分，因此一个 runner 只导入自己的文件，而不是八个 job 各自收集全部 1,400 个测
  试文件。每个 worker 获得自己的 PostgreSQL 数据库与 Redis 数据库编号，挂起 15 分钟的 worker 会被停止并
  打印其日志，`shard_durations.py` 从 job 步骤读取矩阵大小，因此每周的耗时刷新继续工作；`file_shards` 派
  发输入已被移除，因为整文件切分成为默认。最慢的分片从 13 分钟降至 9 分钟，每次完整运行的 runner 时间从
  93 分钟降至 36 分钟，释放了其他拉取请求正在排队的 job 槽位；本地 `make test` 保留其八个按用例均衡的分
  片。([#10048])

- **CI：** CI 新增一个仅出报告的合并队列回归试点。`.github/merge-queue-regressions.json` 列出精选的
  pytest 选择器（85 个后端用例）与 Playwright 模型选择用例，每一项都带有一个人工复查日期；
  一个独立的 `Merge Queue Regression Pilot` workflow——手动触发外加 `merge_group: checks_requested`——会在
  将完整组合与其基线做 diff 之后，针对确切的 merge-group 候选 SHA 运行它们，并上传绑定候选 SHA 的 JSON
  与 JUnit artifact，使失败与证据不完整或缺失保持可区分。该 workflow 只持只读权限，
  从不发布 PR 评论或状态，也不改动任何现有的必需 CI 作业、分支规则或发布流程。
  文档见 `docs/guide/merge-queue-regression-pilot.md`。([#9964])

- **脚本：** 维护者可运行 `python scripts/pr_triage.py snapshot.json`，以 JSON 格式获取 PR 的
  建议优先级、依据和下一步操作。该命令不会对 GitHub 做任何修改。它会将保存的快照（含完整 diff）
  发送给 Codex，后者可能在远程处理这些数据。请勿在快照中包含凭据或私密数据。([#8903])

- **CI：** 符合条件的纯文档 PR 可以跳过后端单元测试矩阵。当每一个变更路径——在无重命名的
  diff 上对照其真实 git 文件模式检查——都落在明确的允许列表中时，`scripts/ci_changed_scopes.py` 会计算
  `docs_only` 输出：根 README 翻译、发布说明与贡献者文档、指南与规划 Markdown、仓库的 `AGENTS.md` 文件，
  以及带位图图片的双语博客文章。混合的代码/文档变更、可执行文件、符号链接、模式或类型变更、
  未知 diff 与 CI 配置保持既有策略，后端契约文档、后端套件会读取的网站指南与打包技能也是如此，
  而 push 与手动运行永远不符合条件。随后，既有的 `default-install-collection` 任务会运行聚焦的 agent 指
  南与 live-test 文档契约，而不是完整收集，分片只在 `docs_only == 'true'` 时跳过。
  该策略已记录于 `CONTRIBUTING.md`。([#9886])

- **CI：** 定时运行的 Extension Compat Watch workflow 在 `REPORT_URL` 输入未设置时不再以
  `ValueError: unknown url type: ''` 失败。该 workflow 传入 `REPORT_URL: ${{ inputs.report_url || '' }}`，
  因此环境变量中是空字符串，而 `scripts/validate_extension_compat.py` 中的
  `os.environ.get("REPORT_URL", DEFAULT_REPORT_URL)` 返回的是这个空字符串而不是注册表默认值，
  随后 `urllib.request.urlopen` 拒绝了它。该查找现在改用 `or DEFAULT_REPORT_URL`，把空值视为未设置，
  因此 watcher 会回退到默认的报告 URL。([#9731])

- **测试：** 两个后端测试不再依赖开发者自己的 `config.yaml`。
  `test_create_support_bundle_writes_ai_triage_entrypoints` 期望 `config_missing`，
  但遗留的配置回退解析到了 harness 安装来源的检出目录，因此仓库根目录下被 gitignore 的 `config.yaml` 顶
  替了临时项目（CI 从不生成它）；autouse fixture 现在会屏蔽这些遗留候选并清除 `DEER_FLOW_CONFIG_PATH`。
  `test_task_tool_sandbox_policy_resolves_offloop` 此前只在 task-tool 模块上为 `is_host_bash_allowed` 打
  补丁，而子智能体注册表经由自己的导入与真实沙箱策略过滤 `bash`，导致以 `Unknown subagent type 'bash'`
  失败；注册表中的那份引用现在也会被打补丁。([#9769])

- **测试：** 扩展宿主检查套件补上了评审后续关于放置与 agent-run 保证的用例。
  `tests/test_extension_placement_guarantees.py` 中的录制模型现在会捕获 `bind_tools` 收到了什么，
  并且每个可见性用例都断言 `web_fetch` 在第一轮被绑定，因此在伪造工具调用驱动运行的情况下，
  空的模型工具列表再也无法空洞地通过。共享的 `remote` fixture 移到 `backend/tests/conftest.py`，
  `test_extension_agent_runs.py` 不再导入其他模块的 fixture，
  两个消费方文件都能在 `--import-mode=importlib` 下收集。新增的过期检查点用例固定了两个行为：
  经较新回合已移走的生产检查点读取制品会以 412 失败关闭，畸形 id 以 422 失败。无生产代码改动。([#9655])

- **依赖：** 在前端锁文件中把 `papaparse` 从 5.7.0 升级到 5.7.1。([#9589])

- **基准测试：** 新增成对的 live 基准，检查被纠正的 DeerMem 事实能否在子智能体交接中幸存。
  `backend/scripts/benchmark/context_snapshot/handoff.py` 让 worker 处于隔离模式，且只改变 lead
  所看到的历史：每一对先在一个一次性的 DeerMem 目录中存储一个审查目标，替换它，再通过新的
  manager 读回；然后 full 组保留历史，而 compact 组强制一次只保留最终请求的生产级摘要。lead 必
  须经由生产 `task` schema 只把纠正后的 basename 派发给真实的 `SubagentExecutor` worker，该
  worker 读取文件一次并返回其字节与行数计数；grader 独立于 worker 的报告检查实际文件并统计读取
  次数。`report.json` 记录每个阶段的 token 用量、墙上时间与工具计数，任何检查失败时运行以退出码
  1 结束。按照基准 README 配置 provider 后，在干净工作区的 `backend/` 目录中运行
  `uv run python -m scripts.benchmark.context_snapshot.handoff --output-dir ../.handoff-run --repetitions 2`。([#9541])

- **测试：** MCP agent-auth 重启测试现在让一个回环监听器跨越 Gateway 启动、SIGKILL 与重启保持打
  开，并把它的文件描述符传给两个 Uvicorn 进程，而不是在读取端口号之后关闭一个临时套接字、让另一
  个进程在子进程绑定之前抢占它。([#9535])

- **测试：** MCP 发现覆盖固定了另一个读取方正在使用共享工具时的选择性 stdio 恢复行为。
  `backend/tests/test_mcp_cache_discovery.py` 中的新用例先以两个失败的用户作用域 stdio 服务器加
  一个共享服务器完成组装，然后收窄选择并重新组装；在正被恢复的服务器停在 `tools/list` 时，一个
  并发读取方选中并调用共享工具。恢复之后，两个被选中的工具都可调用，且全部三个共享的
  `tools/call` 请求都走同一条池化连接。无生产代码变更。
  同一参数化场景现在还覆盖第二种发现失败的情况：当所选的用户作用域 stdio 服务器出错两次时，
  每个请求仍在单个池化会话上带着不完整的目录调用共享工具，而第三次请求会恢复两个工具。([#9493], [#9599])

- **测试：** Gateway 关停套件现在真正运行其 MCP 排空场景，并固定“运行超出排空预算时的记忆刷写”行为。
  `test_lifespan_closes_mcp_sessions_created_during_run_drain` 此前定义了一个 `asyncio` 场景却没有执行它，因此即使关
  停在 transport 仍打开的情况下结束，测试也会通过；现在它会取消活跃的运行，在取消清理期间获取一个池化会话，并断言运行已取消、transport 在持有它的任务上关闭、连接池被清
  空。新增用例把 run 排空预算缩短到 10 ms，并断言超时警告、被保留的终态、一次排空、观察挂起、一次带有独立预算的记忆刷写，以及后端关闭。没有生产代码变更。([#9454])

- **测试：** 已完结运行的重连测试现在拒绝阻塞式 Redis 读取。在 fake 发布运行的结束标记之后，如果 `/join` 或 `/stream` 重连任一发出阻塞的
  `XREAD`，`test_redis_run_reconnect_after_cleanup_reports_gap` 都会立即失败，因为已完结的运行不可能产生新事件；整个序列还获得
  10 秒的安全超时。此前调度延迟可能耗尽两秒预算，使分片在任何断言运行之前就超时。([#9486])

- **沙箱：** 共享的预热池生命周期 mixin 与跨实例所有权存储从 AIO community 包移入
  `deerflow.sandbox`，这是沙箱 provider SDK RFC 的下一个结构性步骤。`WarmPoolLifecycleMixin` 及
  其计时常量现位于 `deerflow.sandbox.warm_pool`，所有权契约、内存与 Redis 存储及工厂现位于
  `deerflow.sandbox.ownership`；六个预热池 provider（AIO、boxd、BoxLite、OpenSandbox、Tenki、
  VeFaaS）以及 AIO、E2B 与 VeFaaS 的所有权导入和两处 E2B 容量调用点都改用规范路径。实现保持不变
  ——四个所有权文件的 git blob 哈希未变——每个 `deerflow.community.aio_sandbox.ownership` 与
  `deerflow.community.warm_pool_lifecycle` 导入路径都经由 re-export shim 继续可用，在仅含内存存
  储的安装上不加载可选 SDK 时 `hasattr(ownership, "redis")` 仍为 False，且 Redis 租约线上格式不
  变，混合版本的 Gateway 在滚动升级期间可以互操作。([#9489])

- **依赖：** 在后端锁文件中把 `opensandbox` 从 1.2.1 升级到 1.3.1，新增传递依赖 `cryptography` 与 `pyjwt`（含其 `crypto`
  extra）的锁定条目。([#9414])

- **CI：** 标签检查器的 JavaScript 分词器不再能在回溯时重新解释正则字面量。在
  `scripts/check_label_declarations.py` 中，`regex` token 备选让未转义的 `[` 既可以打开字符类，
  也可以作为普通文本匹配，因此诸如 `/[a-z][/][\]]\[/` 的字面量存在多种解析，其中一种病态解析
  可能使匹配发生组合式回溯；该模式现在把未转义的 `[` 保留给字符类，使每个字面量只有一种匹配方
  式，JS 与 YAML workflow 文件中的注释仍像之前一样分词。([#9391])

- **CI：** 由迟到的批准所释放的草稿 PR 运行不再能取消该 PR 就绪待审的检查。GitHub 在跳过草稿 job 之前先应用工作流并发，因此较旧的草稿运行过去会赢得共享并发组、取消就绪运行、然后跳过它自己的
  job。跳过 draft 事件的 11 个工作流现在会在 draft 事件时向并发组追加 `-draft`，因此两个运行不再相撞；向就绪 PR 的新推送仍会取消被取代的检查，
  `backend/tests/test_ci_changed_scopes.py` 中的 `test_late_draft_approval_cannot_cancel_ready_checks` 固定了这一区分。
  ([#9287])

- **CI：** 每周一 03:17 UTC，`.github/workflows/backend-test-durations.yml` 会检查是否需要刷新 `backend/.test_durations`。
  如果超过 5% 的用例缺少耗时，或过去 30 天内没有单次提交重写至少一半的基线，工作流会重新测量。若最近三次成功的 `main` 推送中，
  最慢测试步骤与最快测试步骤的耗时差每次都超过最快者的 20%，也会触发测量。
  `make test-shard-manifest` 收集用例后，`make test-shard-sample` 使用独立的基线副本为每个分片采集三个样本。
  `backend/scripts/shard_durations.py` 校验每个样本的分片划分并取每个用例的中位数。定时刷新和手动预览会上传 `backend-durations` 工件。
  只有手动运行并勾选 **Open a draft refresh PR** 时，工作流才会在已有刷新 PR 的情况下跳过测量。只有发布任务具有写权限。
  如果测量期间 `main` 有变动，发布任务会中止，否则会为 `backend/.test_durations` 的变更创建草稿 PR。([#9254])

- **测试：** 三个沙箱行尾属性测试改为直接生成有效片段，而不是抽取后丢弃。在 `backend/tests/test_sandbox_line_endings.py` 中，两个读取属性现在抽取非空文件，且整文件读取
  非空或区间 span 格式良好，并丢弃未使用的旧字符串；只有单行尾属性仍要求非空的 `old_str`。空行分隔符、CRLF 边界规则与多 CR 排除规则保持不变。([#9225])

- **测试：** 双进程技能锁用例改为证明真实的锁竞争，而不是依赖固定等待。在 POSIX 上，`backend/tests/test_skills_custom_multiprocess.py` 中的对等进程通过一个
  只覆盖 `flock` 的 `fcntl` shim，用 `LOCK_NB` 探测停驻写入者的描述符，并经管道报告 `attempted`、`blocked` 或 `acquired`；除非在释放第一个写入者之前探测
  已被阻塞，否则父进程判定失败，此后对等进程继续执行原来的阻塞调用；Windows 保留两秒的互斥检查。协调器恢复测试现在会在 planner 运行之后、模拟重启之前，先等待 shielded driver。
  ([#9224])

- **测试：** auth 类型测试套件只为实际调用 Gateway 路由的测试初始化 SQLite。`backend/tests/test_auth_type_system.py` 用一个
  `make_auth_client` fixture 取代其 autouse 引擎 fixture：该 fixture 为每个此类测试提供一个由其各客户端共享的全新 SQLite 引擎，重置两侧缓存的
  provider，并在测试设置好自己的环境之后再构建客户端（72 次 SQLite 初始化降到 20 次，25 个 Gateway 客户端降到 21 个）。四个 `test_csrf_cookie_*` 检查并入对应
  的注册测试：这些测试现在按名称从同一份真实响应解析 access-token 与 CSRF cookie，验证 CSRF cookie 仍可被 JavaScript 读取，并要求 HTTPS 下各 cookie 生命
  周期相等且为正；缺失密钥的生成改为在全新的临时目录中运行，并断言已保存的 `.deer-flow/.jwt_secret`。([#9219])

- **测试：** 七个 PII 脱敏增长检查把每个计时器校准到每批次 25 ms CPU 时间，取代 `Timer.autorange()` 的 200 ms 默认值。
  `backend/tests/test_pii_redaction_middleware.py` 中的辅助函数保持 1-2-5 的批次递进，用相同的重复次数运行两种输入规模，并取三组交错对的中位数；载荷、
  32,768/65,536 字符的规模、一秒上限与低于 3× 的增长阈值均不变。([#9223])

- **测试：** `backend/tests/test_doctor.py` 中的三个 dotenv tilde 用例不再依赖开发者的 pnpm 缓存。每个伪造的 checkout 都会得到一个能应答 `-v`
  版本探测的桩 `scripts/pnpm.py`，`PNPM_SCRIPT_PATH` 与 `FRONTEND_DIR` 指向它，因此真实的 `doctor.main()` 子进程在本地解析版本，而不是由
  Corepack 把 pnpm 下载进空缓存。([#9227])

- **测试：** 规模增长检查不再在采样前后强制执行完整的垃圾回收。`backend/tests/support/scaling.py` 中的 `_best_time` 现在通过 `timeit.Timer`
  在既有的 `time.thread_time` 时钟上校准与采样，因此循环 GC 只在每个计时循环期间暂停并在其后恢复，而不是在每次采样之前对整个 pytest worker 运行 `gc.collect()`；5
  ms 校准目标、重复上限、N 次取最优的采样、16× 输入规模与 64× 失败阈值均不变。([#9218])

- **测试：** 三个同类回归重复用例被移除，各自都有一个保留覆盖的兄弟用例使其冗余：`test_acceptance_checks.py` 中的
  `test_silent_preceding_segments_keep_output_attributable`（由 `test_wrapped_command_still_matches` 保留）、
  `test_browserless_client.py` 中的 `test_web_fetch_tool_success`（由
  `test_web_fetch_tool_no_warning_for_normal_target_status` 保留，后者现在还断言被提取的响应体），以及
  `test_persistence_bootstrap.py` 中的 `test_empty_with_unrelated_tables`（由 `test_empty` 保留，覆盖全新数据库与只含无关表的数据库）。
  `backend/.test_durations` 中的对应三行被删除。([#9214])

- **测试：** 整文件分片作为可选试点加入离线后端分片：`make test TEST_SPLIT=files`，或在手动 **Unit Tests** 运行中使用
  **Assign whole files before pytest collection** 输入。新的 `backend/scripts/pytest_file_shards.py` pytest
  插件按各测试文件的 `.test_durations` 总时长为其赋重（未测量的文件取已测量权重的中位数），从最重者开始、平局保持稳定地分配整文件，并在收集阶段跳过其他 worker 的文件，使每个模块恰好只在一个
  worker 上导入；push、PR 与普通 `make test` 保持按用例拆分，插件拒绝第二次拆分或计时刷新。把 `_ensure_admin_user` 的导入移到 provider 补丁之前，
  修复了文件拆分在 `test_ensure_admin.py` 中暴露的导入顺序依赖。([#9213])

- **测试：** 五个 remote-search 契约测试现在只在 `backend/tests/support/remote_search.py` 中定义一次，由 Boxlite、OpenSandbox、
  Tenki 与 E2B provider 套件继承，这些套件仍提供各自的适配器并运行真实的 shell 命令；测试文件净减 822 行，没有删除任何用例（52 个 duration 键移动位置）。
  小型工厂函数取代重复的 service、executor 与 bus/store/manager 搭建，每次调用都提供全新状态；MCP 探针检查其子解释器的退出状态；压缩测试在 stub 其父级之前先加载真实的
  middleware 叶子，因此能够单独通过。([#9204])

- **测试：** 共享路由测试现在在任何 fixture 搭建之前就跳过不受支持的存储组合，因此 35 个不兼容组合不再为了一次跳过而专门创建数据库和历史，完整的 matrix、参数 ID 与跳过消息保持不变。空的
  SQLite schema 只实体化一次，每个用例拥有自己的文件、engine、会话与客户端（PostgreSQL 为每个用例保留私有 schema）；runtime-lifecycle
  辅助函数只在注册其用户期间调低 bcrypt 成本——注册仍然经 HTTP 进行，使用新盐值与真实哈希。([#9203])

- **测试：** 真实 worker 的回滚测试不再干等租约到期。准入与计划回滚套件共享一个函数作用域的应用时钟，每个用例都从存储实际签发的租约出发：停驻回滚、续租、把时钟推过原始截止时间，
  然后同时验证持久化与内存两种过期状态，而有界等待仍按真实时间推进。周期性续租重试会等待一个 event，直到截止时间检查完成；worker 测试显式覆盖两种终态 GC 日志级别。18 个回滚变体的本地累计耗时从约
  74 秒降到 1.5 秒。([#9202])

- **CI：** 后端单元测试工作流现在把离线套件分摊到八个分片而不是六个：matrix 列出第 1-8 组，每个 job 从 `strategy.job-total` 读取其拆分数，并按时长基线均衡。
  `backend/Makefile` 中的 `make test` 运行同样的八组，从其分片目标推导 `TEST_JOBS`，`TEST_JOBS=1` 仍为串行；贡献者文档与分片调度器测试已同步更新以保持一致。
  ([#9172])

- **依赖：** 在 `examples/deerflow-extension-office-preview/package.json` 中用 npm override 把 Office 预览扩展的传递依赖
  `unzipper` 固定到 0.12.5：ExcelJS 4.4.0 请求 `^0.10.11`，这使其停留在有漏洞的 0.10.14 (GHSA-2756-j7rr-9464)；lockfile 与
  `THIRD_PARTY_NOTICES.md` 已重新生成。([#9160])

- **渠道：** IM 控制平面行为现在由重放测试固定。注册在重放 Gateway 中的一个纯文本测试适配器，让 Chromium 能通过生产环境的设置页面与 Gateway
  路由，演练运维者设置以及用户的待处理挑战、平台确认、账号回读与个人解绑。新的后端测试套件在离线 transport 上同时启动飞书、Slack、Telegram、QQ 与 GitHub，
  并检查共存（禁用 Slack 后其余渠道仍接收消息；经签名的 GitHub 事件能到达两个已配置的智能体）、共享 PostgreSQL 的两个 channel 服务之间的 GitHub 重投、
  按 owner 的线程与附件隔离以及诊断信息脱敏，取代了仅使用 mock 的目录浏览器测试。([#9094])

- **CI：** 现在，凡是可能触及 `website-production` 部署密钥的变更，在合并时都需要 website-maintainer 的批准。新增的 `.github/CODEOWNERS` 将
  `.github/workflows/`、`scripts/deploy_website.py` 与 CODEOWNERS 文件本身指派给 website
  维护者；`backend/tests/test_deploy_website.py` 中新增的回归测试会对每条受保护路径解析出最后一条匹配的规则，因此后出现的宽泛规则无法悄然接管某条路径。
  `docs/guide/deployment.md` 还纠正了部署队列的说明：等待批准的运行会占住队列，因此要发布最新的 `main`，应取消过期的等待运行。([#9053])

- **CI：** stale workflow 现在保护其关联 pull request 仍活跃的 issue。每次 stale 扫描之前，新的
  `protect-linked-issues` job 检查每个开放 issue 的 GitHub 关联开放 PR，在其中之一 30 天内有过更新时
  添加新的 `active-pr` 标签并清除该 issue 的 `stale`，一旦没有活跃的关联 PR 再移除 `active-pr`。stale
  job 随后在其之后运行并把 `active-pr` 视为豁免，手动 dry run 保持只读，
  `backend/tests/test_label_declarations.py` 中的离线 Node 重放固定这一调和逻辑。([#9065])

- **依赖：** 通过 `frontend/pnpm-workspace.yaml` 中作用域限定的 pnpm override
  （`cross-spawn@>=7.0.0 <7.1.0`）把前端的传递依赖 `cross-spawn` 从 7.0.6 升到 7.1.0，修复
  GHSA-ghv9-86vm-4v8m；ESLint 与 Execa 下的 lockfile 条目解析为 7.1.0。([#8974])

- **CI：** 新的 `Website Deploy` workflow 在每次有触及前端构建所读文件的 `main` push 时，或在手动 dispatch 时，
  把 deerflow.tech 发布到 BytePlus veFaaS。不含 secret 的构建任务用 `scripts/deploy_website.py` 打包 standalone 输出；
  部署任务在评审者门控的 `website-production` environment 下运行，先发布 staging 再发布 production，对每个公开 URL 做冒烟检查，
  并在检查失败时重新发布上一个修订。`backend/tests/test_deploy_website.py` 固定了打包、发布流程与 secret 边界。([#8955])

- **CI：** 定时运行的 `actions/stale` workflow 会标记不活跃的 issue 与 pull request，并在 90 天无活动后将其
  关闭，避免 tracker 积压被弃置的工作。每日清扫会把安静 30 天的 issue 与 PR 标记为 `stale`，再安静 60 天后
  关闭，任何活动都会解除 `stale`，豁免 `keep-open`、`P0` 与 `P1`——对 pull request 还豁免 `reviewing` 与
  草稿——并提供 dry-run dispatch；该任务持有 `actions: write` 权限，因此触及操作上限的清扫可以替换其续传
  缓存并继续执行。triage workflow 会在 pull request 收到新提交时清除 `stale`，测试固定了权限并重放清除标签
  的脚本，策略记录在 `docs/guide/issue-pr-lifecycle.md`。([#8863])

- **持久化：** 移除 `ScheduledTaskRepository.delete`，它仅在所有者检查通过后删除任务，且没有生产调用方；Gateway 通过
  `delete_with_queue_cancellation` 执行删除，该方法在某次执行正在启动或运行时拒绝删除，并取消排队中的执行。其余的
  删除路径针对真实 SQLite 覆盖了非所有者、排队中和启动中三种情形。
  ([#8529])

- **持久化：** 移除 `ChannelConnectionRepository.close`，它释放的是进程全局的持久化引擎，而不是该仓库自身拥有的任何
  资源，因此清理一个仓库会切断进程中的所有存储。测试之外没有任何调用方；测试现在直接关闭引擎。([#8515])

- **依赖：** 在 `backend/uv.lock` 中把传递依赖 `opentelemetry-api` 的锁定条目从 1.45.1 升级到 1.45.2。
  ([#8473])

- **依赖：** 在 `backend/uv.lock` 中把传递依赖 `wcmatch` 的锁定条目从 10.1 升级到 11.2。
  ([#8464])

- **依赖：** 在前端锁文件中把 `next` 从 16.4.1 升级到 16.4.5。
  ([#8455])

- **CI：** pull request 无法影响的后端与前端 CI 任务现在会被跳过。共享的 `changes` 任务在合并提交上运行
  `scripts/ci_changed_scopes.py`，按 diff 范围控制后端单元测试分片、默认安装收集和 `lint-backend`，以及前端单元测试
  与 lint 任务；push、`.github/` 变更和无法解码的 diff 会运行所有范围。`frontend-scope-reads` 守卫在每个 PR 上
  不受门禁地运行，被取代的运行会被取消。
  ([#8435])

- **测试：** 从后端与前端测试套件中剪除 76 个冗余、失效以及靠 grep 源码断言的测试套件（79 个文件，约 9,000 行）。
  ([#8433])

- **CI：** 离线基准测试套件（`test_bench_*.py`）现在带有 `benchmark` 标记，并从核心后端分片中移出，改由路径触发的
  `backend-benchmark-tests.yml` workflow 运行，因此基准测试脚本不再拉高无关 PR 的耗时。本地可用
  `make test-benchmark` 运行。
  ([#8414])

- **测试：** 移除三个冗余的后端套件（`test_image_result_idna_hosts.py`、
  `test_safety_finish_reason_graph_integration.py`、`test_stream_get_action_rejected.py`）：覆盖率、AST 变异与
  缺陷回退检查均确认其覆盖已在其余套件中重复。
  ([#8413])

- **测试：** 通过把租约/轮询 fixture 缩短到其行为下限、缓存试运行（dry-run）的 `make` 探测，以及在传输时刻观察工件
  传输期限，在 7 个慢速套件中消除了约 140s 的空等与 SIGTERM 宽限超时。
  ([#8374])

- **测试：** 将 57 个零散的单修复测试文件合并为 8 个模块套件，重新映射分片时长表，并更新 deermem-eviction 基准测试
  README 中的命令；被测代码没有任何改动。
  ([#8372])

- **测试：** 移除 32 个被取代的测试套件——语句/分支覆盖率、mutmut 热点变异测试以及 20 次历史缺陷重放均表明其冗余；
  并把 9 个文件中 `inspect.getsource` 风格的断言改写为行为化的运行时断言。隐藏答案与压缩哈希回归用例并入
  `test_channels.py` 和 `test_compaction_event_identity.py`，扩展契约的默认返回值改为直接断言。
  ([#8362])

- **CI：** 分诊 workflow 现在会给 `deploy/` 变更打上 `area:ci` 标签。Helm chart 目录树此前没有 `AREA_RULES` 条目，
  因此仅改 chart 的 PR 在合并时没有区域标签，也从未被路由给负责该 chart 的评审者；离线标签重放测试现在覆盖 chart
  路径，这一缺口不会再次出现。([#8285])

- **CI：** 后端单元测试 workflow 现在运行六个分片而不是四个，分片数量取自 `strategy.job-total`，因此矩阵与
  `make test-shard` 不会彼此漂移。
  ([#8164])

- **测试：** 为 `deerflow.utils.bash_exit` 与 `deerflow.utils.goal_objective` 补充边界覆盖。新套件固定了
  `bash_exit_status` 对 `Exit Code:` 结尾的精确 `(status, marker)` 返回——包括内嵌短语、带符号的零、负数与超时码、
  尾随空白，以及超出 CPython `sys.get_int_max_str_digits()` 上限的数字串（若 `int()` 发生回归则会在此抛错）——
  同时覆盖 goal-objective 的输入边界。生产代码无改动。
  ([#8048])

- **CI：** PR 分诊现在把 harness 的每个目录树都标为 `area:backend`。该规则此前逐一枚举映射到后端的 harness 子目录，
  而不是排除携带更具体标签的目录树，因此 `deerflow/` 下 28 个目录中的 13 个——`community/`、`authz/`、
  `scheduler/`、`storage/`、`tui/` 等——不匹配任何区域规则，只涉及这些目录的 PR 最终没有任何标签。现在 harness
  作为整体参与匹配，排除六个带有专属标签的目录树（agents、subagents、reflection、sandbox、skills、mcp）。
  ([#8029])

- **依赖：** 在 `backend/uv.lock` 中把传递依赖 `oauthlib` 的锁定条目从 4.0.0 升级到 4.0.1。
  ([#8014])

- **前端：** 在 `frontend/package.json` 中声明 `engines`：`node >=22` 与 `pnpm >=10.26.2`，与锁定的
  `packageManager` 一致，使包管理器能在不支持的 Node 或 pnpm 表现为令人困惑的失败之前先行告警。([#7952])

- **工具：** 把 `get_available_tools` 的配置过滤合并为单次 `_select_tool_configs` 遍历。组、宿主授权、对话读取者、
  知识与 host-bash 排除此前以顺序重建列表的方式运行；现在它们变为逐条目的判定条件，在单次遍历中求值，全局性判定
  （`knowledge_base.enabled`、host-bash 许可）只在开头计算一次，可同步调用的包装则移入最后的去重链。行为无变化。
  ([#7950])

- **依赖：** 在 `backend/uv.lock` 中把传递依赖 `pyasn1` 的锁定条目从 0.6.4 升级到 0.6.5。([#7796])

- **测试：** `tests/test_channel_credential_staging.py` 现在能在 Windows 上通过。`_age` 辅助函数此前把仅 POSIX 支持的
  `follow_symlinks=False` 传给 `os.utime`，在 Windows 上会抛出 `NotImplementedError`，使 9 个测试尚未执行任何实质
  内容就失败；该标志现在改为关键字参数，仅由需要它的 POSIX 专属符号链接用例转发，因此 Linux 与 macOS 上的符号链接
  覆盖保持不变。
  ([#7750])

- **依赖：** 在后端锁文件中把 `langgraph` 从 1.2.9 升级到 1.2.14，并随之把 `langgraph-sdk` 从 0.4.4 升级到 0.4.10。
  ([#7703])

- **依赖：** 在 `backend/uv.lock` 中把传递依赖 `dnspython` 的锁定条目从 2.8.0 升级到 2.9.0。([#7701])

- **依赖：** 在后端锁文件中把 `langgraph-api` 从 0.10.0 升级到 0.15.0。([#7700])

- **依赖：** 在 `backend/uv.lock` 中把传递依赖 `multidict` 的锁定条目从 6.7.1 升级到 6.9.1。([#7660])

## [2.2.0] — 2026-10-29

本节累积面向 **2.2.0** 里程碑（[2.2.0](https://github.com/bytedance/deer-flow/milestone/3)）的工作。
该里程碑随本次发布收尾，共合并 **1068 个拉取请求**。

### 新增

- **插件：** 新增仅管理员可访问的 `GET /api/plugins/diagnostics` 端点，
  返回 Gateway 进程保留的扩展诊断的脱敏快照。每个条目带有 `source`
  （限制为至多 256 字符的点分标识符，其他值一律返回 `[redacted]`）、
  限定为 `debug`/`info`/`warning`/`error` 的 `level`，以及固定的
  `summary` 分类——扩展加载、注册、路由挂载或服务启动/停止——分类按
  消息前缀选取，绝不使用原始异常文本，后者仍留在 Gateway 日志中。响应
  以 `Cache-Control: private, no-store` 发送。([#7612])

- **扩展：** agent-teams 示例扩展获得持久的团队公开状态：三个新的模型
  工具 `publish_team_state`、`read_team_state` 和 `update_team_state` 让
  成员能够存储目标、计划、发现、问题和需求，这些内容在共享消息窗口之外
  持续存在。发布按成员 `request_id` 幂等；更新使用 `expected_revision`
  乐观并发，过期的写入方收到当前条目而不是覆盖它；条目携带创建者/编辑者
  与来源归属；状态有界于 20 个条目和 16,000 UTF-8 JSON 字节。活跃状态会
  注入每个成员的共享上下文、排在近期消息之前；团队浏览器页面显示状态
  快照，并附有指回来源对话的链接。([#7611])

- **模型：** `moonshot-cn` 受管预设现在识别 `kimi-k3.1-pro` 和
  `kimi-k3.1-pro-highspeed`：必需思考、保留推理历史、支持视觉，并使用
  原生 `reasoning_effort` 取值 `low`/`high`/`max`（默认 `max`；不支持的
  取值回退到默认）。在官方 `https://api.moonshot.cn/v1` 端点上，
  `PatchedChatDeepSeek` 现在会从最终请求中省略 `thinking` 和固定的采样键
  `temperature`、`top_p`、`n`、`presence_penalty`、`frequency_penalty`
  ——包括通过 `extra_body` 提供的副本，且不改动调用方拥有的映射——让
  Moonshot 应用它自己的固定值。端点检查匹配包含 `extra_body.model` 覆盖
  在内的生效请求模型；Kimi K2.5、未知 ID 和其他端点保持不变。([#7566])

- **jina：** 每次 Jina 抓取结束输出一条有界的 DEBUG 完成摘要——一行
  `Jina crawl completed`，带 `outcome`（`success`、`error` 或
  `cancelled`）、分类后的 `reason`（`success`、`empty_response`、
  `response_limit`、`invalid_configuration`、`nonretryable_http`、
  `attempt_exhaustion`、`retry_after_unfit`、`budget_exhaustion`、
  `request_failure` 或 `cancellation`）、在调用开始时计数的 HTTPX
  `post`/`stream` 尝试次数，以及度量实际等待时长的单调
  `elapsed_seconds`/`backoff_seconds`，包括被部分取消的睡眠。由仓库根
  `config.yaml` 的 `log_level: debug` 启用；INFO 级别不输出任何内容。
  摘要不包含 URL、凭据、请求头、响应体或异常文本，日志处理器失败会被
  吞掉，因此诊断输出绝不会掩盖结果或取消；返回值与错误日志不变。([#6504])

- **运行时：** 将 Web UI 的语言设置（设置 > 外观，`en-US` 或 `zh-CN`）
  以仅限单次请求的 `context.locale` 带入运行：网关按有限允许列表校验该值，
  并剥离遗留的 `configurable` 副本，使其永远不会成为检查点默认值；
  `DynamicContextMiddleware` 将其投影为隐藏的
  `<response_language_preference>` 人类消息，输入净化会阻止不可信输入
  伪造该消息；除非用户明确要求其他语言，主智能体都会用该语言撰写回复。
  内置 DeerMem 会为经 PII 脱敏的排队消息副本打上 `deerflow_ui_locale`
  标记，并用首选语言写入新事实与摘要文本，但不改动已存储的事实、JSON
  键或记忆后端 API。没有受支持 locale 的运行仍从最新消息推断语言。([#7294])

- **批处理：** 新增对已持久化子智能体批量结果的浏览器查看：新的经属主
  校验的 `GET .../subagent-batches/{batch_id}/items/{position}` 路由由
  `SubagentBatchService.read_browser_batch_item` 提供，返回报告、验收、
  计时与证据字段的固定投影，既不暴露提示词或执行规格，也无需存活的
  批处理 worker 或提供方拉取即可工作。其证据快照对 `knowledge_sources`
  v1 RAGFlow 字段做白名单过滤，并在读取时对遗留行重新限定边界（100 个
  来源、512 字符名称、256 字符 ID、16,000 字符文本、最多 100 个有效页），
  超出部分计入省略数而不是返回超大数据。工作区批处理面板新增逐条结果
  对话框，以引用的证据渲染报告，并在重试或状态变更后刷新。([#7006])

- **知识：** 发布可选的 `deerflow-extension-knowledge-platform` 示例扩展
  （知识工作的第三阶段）：由运维方配置的平台连接复用知识管理的
  `ManagementProvider` 工厂，并提供层级逻辑空间（最多 500 个空间、每个
  200 名成员、1 MiB 策略 JSON），其 `blocked`/`viewer`/`editor`/`manager`
  成员从祖先继承资源、操作、工具与处理默认值，且只能收紧它们。位于
  `/api/extensions/knowledge-platform` 下的路由提供仅管理员可用的策略
  快照、带版本号校验的原子策略替换（过期返回 `409`，写入在
  `BEGIN IMMEDIATE` 下进行），以及按空间路由的管理操作——它们叠加宿主
  插件对两个命名空间的授权、管理员下限、空间授权以及既有的适配器与
  上游授权。空间策略只管辖这些路由——不会改变 `knowledge_search` 的
  路由，也不授予聊天检索；SQLite 失败返回净化后的 `503`。([#7417])

- **运行时：** 为已完成的运行发布权威的 `run.terminal` 追踪事件：属主
  worker 的收尾流程在最终提交 ACK 与 Journal 排空之后、证据回执捕获
  之前，通过事件存储的原子 `put_if_absent`（`confirm_terminal_event`）
  将其确认为运行范围内的单例，携带最终状态（`success`、`error`、
  `interrupted` 或 `timeout`）以及 `protocol_version: 1` 元数据。确认要求
  `RunManager.terminal_event_status`——一条归因于本 worker 的最终
  ACK——因此读取到匹配行或回滚产生的中间 ACK 均不构成授权，冲突或未知
  结果会让封存失败且不改变业务状态。终止确认现在还要求一次显式成功的
  `update_status` 持久化写入，运行事件流契约也补充记录了这一新增
  事件。([#7134])

- **项目：** 新增 `search_project_documents` 项目架工具：先在整个项目架
  上匹配文档名称与摘要，只有命中过少时才在解码字符预算内进行内容扫描
  （`projects.search_max_chars_per_document`，每篇文档默认 1,000,000；
  `projects.search_max_total_chars`，整个项目架默认 8,000,000；两者每次
  调用都会读取，无效组合会将其重置为默认值）。内容命中携带原文的字符
  偏移和中和后的摘录，可交给 `read_project_document(offset=...)` 使用，
  且搜索绝不会触发即时文档转换。项目架通过一次快照查询物化，并由两个
  层级共享，因此并发的上传或回收站操作不会造成命中重复或遗漏；结果会
  报告 `stop_reason`、跳过计数以及封顶的已截断/未扫描 ID 列表，部分
  覆盖永远不会被声称为完整。配置版本升到 62。([#7286])

- **渠道：** 为飞书待处理卡片注册表新增线程级生命周期辅助方法——
  `discard_thread` 退役一个线程注册的所有待处理卡片，`prune_expired`
  丢弃 TTL 过期的条目，`get_pending_entry` 读取条目但不消费它——并把
  退役接入对话生命周期：`ChannelManager` 在 `/new` 时查找旧线程并调用
  新的 `Channel.on_thread_replaced` 钩子，飞书以丢弃该线程的注册条目
  来实现它，使过期的卡片按钮点击被拒绝而不是滞留。([#7357])

- **插件：** 新增 `deerflow-extension-report-sections` 示例扩展：有状态的
  `save_section` 模型工具把长报告逐节存入插件自己的 SQLite 文件（按用户
  与线程划分范围；大纲存于索引 0，各章存于 1..N，每节上限 24,000
  字符），最后一次 `section_index=999` 调用把所有已存小节组装成一份
  markdown 文档并作为工具工件交付，只有一行简短状态重新进入模型上下文，
  完整报告不占用上下文预算。组装会丢弃重复小节标题的开头标题行，并
  拒绝超过 60,000 字节上限的组装文档，各小节保持已存储状态。([#7371])

- **知识：** 新增可选的 `deerflow-extension-knowledge-management` 扩展，
  将文档摄取到 WeKnora v0.8.3 知识库，并报告由提供方持有的处理快照，
  不触碰核心检索。`/api/extensions/knowledge-management` 下的路由覆盖
  能力、摄取、状态、重新处理与取消，每个都要求非内部的管理员主体，
  外加 `config.yaml -> plugins:` 中针对确切用户、连接、知识库与操作的
  运维方授权。快照规范化上游状态（无法识别的状态保持 `unknown`），不
  虚构任务 ID 或分阶段成功；写入绝不自动重试；父子知识库上的 chunk
  覆盖以 `422` 失败；凭据缺失经 `ManagementCredentialUnavailable` 映射为
  `503`；日志只保留异常类型、HTTP 状态与固定类别。([#7293])

- **扩展：** 新增 `deerflow extensions list --json`，将既有的
  `list_configured()` 清单按配置顺序序列化为 JSON 数组，只含 `name`、
  `package`、`entry_point`、`enabled` 与 `required`；未配置的包保持
  `"-"`，空清单打印 `[]`，默认表格输出不变。整个清单在任何 stdout 写入
  之前完成校验，因此配置错误仍以非零码退出、诊断输出到 stderr 且无
  部分输出；列举从不解析 entry point，也不暴露私有的插件配置或源
  元数据。([#7351])

- **工作流：** 为 workflows 扩展新增第 4 阶段的多网关协调：共享的
  PostgreSQL `storage_url` 退出 SQLite 单属主锁，因此在一个网关上启动的
  工作流可以在另一个网关上查看、审批、恢复或取消，且租约到期后的恢复
  仍需会话授权而非无人值守——恢复方用户提供新的能力凭据。宿主新增
  `extension_execution_leases` 表（迁移
  `0048_extension_execution_leases.py`）；公共 API 新增 `ExecutionFence`，
  `AgentRuns.start`/`cancel` 在准入或取消事务内以行锁检查用户、持有者、
  epoch 与到期时间，失败即关闭，且不提供运行心跳或跨进程流桥接。
  SQLite 模式保留第 3 阶段的单属主契约。([#7138])

- **智能体：** 新增只读内建工具 `inspect_run_status`，返回当前运行的
  无内容 JSON 快照——令牌用量合计、消息与工具调用计数、待处理与进行中
  的待办计数、是否存在压缩摘要，以及以上次模型报告的输入对有效模型所
  配 `context_window` 计算的上下文占用（`used_input_tokens`、
  `limit_tokens`、`fraction`）。当运行前的消息 ID 记录在
  `CURRENT_RUN_PRE_EXISTING_MESSAGE_IDS_KEY` 下时，计数以当前运行为
  范围，否则标记为 `visible_state`（若压缩已移除全部运行前 ID，则保留
  不确定的标记而不声称运行范围）；当 `task`/`batch_task` 派发消息已把
  已完成子智能体的用量并入自身时，其输入计数会从占用估算中排除。该
  工具绝不返回对话或待办文本。([#7297])

- **社区工具：** 将 You.com 的 `web_search` 工具迁移为基于
  `httpx.AsyncClient` 的协程；此前的同步 `httpx.Client` 版本在 `ainvoke`
  下运行于默认执行器，整个网络往返期间占用一个线程池线程，导致并行的
  提供方查询彼此排队。API 密钥与配置的 `max_results` 现在通过
  `asyncio.to_thread` 在单次 `_resolve_tool_settings` 读取中解析，
  `User-Agent` 的冷启动包元数据读取只在首次调用时离开事件循环执行，
  后续调用命中内存缓存。
  `backend/tests/blocking_io/test_youcom_search_async.py` 固定了循环线程
  请求、循环外配置查找与所用客户端工厂——这些覆盖仅靠线程断言是
  发现不了的。([#7186])

- **工具：** Exa 的 `web_search` 与 `web_fetch` 工具可通过按工具配置的
  `base_url` 条目（最高优先级）或 `EXA_BASE_URL` 环境变量指向
  Exa 兼容的提供方，两者都未设置时回退到 SDK 默认的
  `https://api.exa.ai`。覆盖值必须是带主机和有效端口、无查询串或片段的
  绝对 `http://`/`https://` URL；空白与末尾斜杠会被去除，无效值会引发
  配置错误，既不回显配置值，也绝不回退到其他主机。由于自定义后端在其
  自己的网络中抓取页面，`web_fetch` 会用 `validate_delegated_backend_url`
  对配置的 base URL 做筛查，拒绝解析到环回、私有或不可验证地址的值，
  除非工具条目设置 `network_isolation_confirmed: true`。API 密钥通过
  `x-api-key` 请求头发送给配置的主机。([#7306])

- **社区工具：** 新增 `deerflow.community.jsonify.tools:dataset_rows_tool`，
  一个只读工具，返回受维护 Jsonify 数据集的行，让智能体读取当前表格而
  不是抓取页面。运维方在工具条目（`datasets`、`max_rows`）中把数据集
  名称映射到 serve URL；模型按名称选择，永远看不到 URL——该凭据必须是
  https 且不含 userinfo，在任何请求之前通过 `validate_public_http_url`
  校验，并从错误文本中脱敏，传输失败只报告异常类型。分页遵循
  `has_more`/`next_offset`，数据集版本在第一页之后固定，遇到空页或不再
  前进的游标即停止，行数按 `max_rows` 封顶并带 `truncated` 标记，并剥离
  `_parent_row_id`/`_source_key` 系统列。([#7253])

- **模型：** Web 对话新增按作用域的模型控制：只读的 `POST /api/models/resolve`
  端点将调用方的直接输入与中英文选择短语匹配，返回作用于 `task`、`turn` 或
  `conversation` 的决定，并用 `model:use` 授权解析出的选择，因此被识别但被拒绝
  的名称会变成 `unavailable`，而不是退化为任务文本。模型最多可声明 16 个
  `aliases`；聊天页面通过人工输入提示解决歧义结果，并按线程保存对话级选择。
  显式选择只经运行期专用的上下文键 `model_selection_requested` 与
  `subagent_model_name` 传递，在组装时跳过优雅的默认替换兜底；
  `task_tool` 接受子智能体各自的 `model_name` 并在分发时重新授权。([#7249])

- **社区工具：** GroundRoute 的 `web_search` 与 `web_fetch` 工具迁移为基于
  `httpx.AsyncClient` 的协程；两者此前都用同步的 `httpx.Client`，因此经
  `ainvoke` 调用的工具会在默认执行器的线程上占住整个网络往返，并行的提供方
  查询只能相互排队。现在每次调用都通过一次 `_resolve_tool_settings` 读取解析
  API key 与配置的 `max_results`（`web_fetch` 也复用该读取，取代被移除的
  `_get_api_key` 包装），并经 `asyncio.to_thread` 执行，让配置文件读取不占用
  事件循环。`backend/tests/blocking_io/test_groundroute_search_async.py`
  固定了三条约束：在事件循环线程上发起请求、在循环外读取配置，以及所用的
  客户端工厂。([#7183])

- **部署：** 生产 Docker 命令现在可以用 `DEER_FLOW_COMPOSE_ENV_FILE` 选择根目录
  下的 dotenv 文件，例如 `DEER_FLOW_COMPOSE_ENV_FILE=... make up`。启动器解析出
  唯一路径，相对选择器以检出根目录为基准，并把同一个文件提供给 Compose
  `--env-file` 插值、`docker/docker-compose.yaml` 中 Gateway 与 provisioner 的
  `env_file` 条目（现为 `${DEER_FLOW_COMPOSE_ENV_FILE:-../.env}`）、密钥解析
  探测以及 `UV_EXTRAS` 构建额外依赖的发现，从不把它当作 shell 代码执行。显式
  选择器缺失、是目录或不可读时会在调用 Docker 之前直接失败，而文件删除后
  `make down` 仍能停止整个栈；不设置或为空的选择器保持可选的仓库根 `.env`
  默认值。([#6522])
- **HITL：** 新增独立于推理模式的 Ask、Auto、Full 工具权限模式。Auto 通过单独的
  无工具模型调用审核具体操作，默认复用现有模型配置；不确定或高风险操作转人工审批。
  卡片展示完整参数，支持批准、拒绝、修改参数及可撤销的会话精确授权。主代理审批通过
  checkpoint 支持重启恢复；交互式子代理通过属主限定的通道等待，并处理取消和过期。
  所有模式均保留部署规则和账户权限，个人/平台 MCP 连接、参数和策略均参与授权绑定。
  默认关闭；`config_version` 66。

- **MCP：** 按未变更的服务器缓存完成包装的工具，仅在绑定对账后重新发现缺失或配置
  发生变化的服务器。将成功但未发现工具的结果与发现失败分开保存，并保留代际、共享
  重置与 stdio 属主围栏。([#6795])

- **渠道：** 在 Web UI 中填写的 IM 机器人凭据改存到共享的 `channel_runtime_configs`
  表（迁移 `0044_channel_runtime_configs`），不再写入每台主机上明文的
  `channels/runtime-config.json`。每个 provider 的配置用 `DEER_FLOW_CREDENTIALS_KEY`
  加密；断开连接记为一条明文墓碑，仍会覆盖 `config.yaml` 中的配置；每次保存都会递增
  该 provider 的 `version`。每个 Gateway 实例在每次请求时重新读表（路由不再把合并后
  的配置缓存在 `app.state` 上）；启用 `channels.leader_lease` 时，持有者在每个续约
  周期比对版本号，因此在任一实例上保存凭据或断开连接，都会在一个续约周期内到达平台
  连接，而不必等持有者下次重启；接管租约的实例会读到断开状态，不会复活缓存中的旧凭据。
  首次启动会导入已有的 `runtime-config.json`（表中已有的 provider 保留其行）并删除该
  明文文件，因此回退到旧版本需要重新填写 UI 配置的机器人。没有可用密钥时，保存凭据
  返回 `503` 而不是以明文存储，密钥无法解密的行视为未配置。`database.backend: memory`
  仍使用 JSON 文件。 ([#6988])

- **渠道：** 飞书渠道上基于选项的澄清改为渲染为可交互的按钮卡片，而不是纯文本：每个
  选项变成一个按钮（最多 4 个——再多时纯文本路径更易读），点击选项即可完成澄清，
  效果与输入该选项完全相同，卡片会原地更新以显示所作决定。渠道管理器把澄清中间件
  结构化的 `human_input` 载荷附加到出站元数据中，各渠道无需 Gateway 协议变更即可渲染
  更丰富的交互形式；点击通过现有 WebSocket 长连接到达，回调注入一条携带
  `human_input_response` 的隐藏入站消息，使运行在原对话线程上恢复，与 Web 卡片行为
  一致，且不会出现在对话记录中。点击绑定不可猜测的、由中间件签发的请求 id、发起者的
  `open_id` 以及一次性消费——身份不匹配时该入口保留给真正的发起者，重放和过期卡片只
  弹出 toast 提示，进程本地注册表在多 worker 部署下按失败关闭处理（已在文档中说明的
  限制）。由 `channels.feishu.card_interaction_enabled`（默认关闭）控制，因为飞书应用
  需要在回调配置页签下一次性订阅 `card.action.trigger`，并发布一个新的应用版本。
  ([#6670])

- **工具：** 延迟工具发现新增 `keywords:` 查询模式，跨工具名称和描述做不区分大小写的
  字面子串匹配、词序任意，因此 `keywords: notebook jupyter` 现在能找到
  `jupyter_notebook`，而正则路径此前会把整个查询当作一个模式从而错过它。结果按去重后
  的词条覆盖数排序，其次按名称命中排序，并列时按目录顺序稳定排列，上限为 5 个工具；
  前缀之后最多处理 256 个字符和 16 个不重复的空白分隔词条，标点保持字面含义。裸正则
  查询、`+required`、精确且不设上限的 `select:` 以及 schema 晋升均保持不变。([#6659])

- **鉴权：** 设置页新增仅管理员可见的“用户”页面，被禁用的账号现在会在每一个会话相关
  的界面上得到明确说明。新增的 `core/auth/admin-users.ts` 客户端调用
  `GET`/`PATCH /api/v1/admin/users`（PATCH 只发送 `{disabled}`，userId 做 URI 编码）；
  `UserSettingsPage` 每行列出邮箱、只读角色和禁用状态，并提供停用/恢复开关，原样展示
  Gateway 返回的“最后活跃管理员”409 详情；导航入口对非管理员隐藏，`?settings=users`
  深链接通过一个穷举的分区映射校验。401 `account_disabled` 响应体在 SSR、共享 fetcher
  和 `AuthProvider.refreshUser` 三条路径上都映射为专门的认证结果，并重定向到说明原因
  的登录页，其余 401 仍保持现有的 `?next=` 往返；被禁用的账号不保留 `next`，
  `userSchema` 保持不动，因此来自没有该字段的后端的行仍按启用状态渲染。([#6641])

- **技能：** 含畸形 YAML 的自定义技能不再从技能列表中无声消失。管理员会在
  “能力中心 → 技能”中看到一个“无法加载”分区，列出自己 YAML 畸形的自定义技能，
  附带包内相对文件路径、可用时的实际行/列号，以及一条针对性的冒号加引号提示；诊断数据
  来自单独的 `GET /api/skills/diagnostics/custom` 响应，带有稳定的错误码，并且绝不会
  变成可加载的技能、目录条目或斜杠选择器条目——解析仍然严格。上报前会先解析包与文件
  路径并做属主检查；其他用户的、legacy/全局、公共、集成以及外部链接的包都被排除，响应
  中不含主机路径、源码摘录或原始异常。“重新加载技能”会先调用现有的管理员 reload
  端点再重新拉取两个列表，为后续运行保留本地/对等缓存失效；进行中的运行保留各自的
  快照，重载失败时警告保持可见。([#6623])

- **项目：** 项目架上的文档可以携带一个可选开启的 LLM 摘要，让智能体的检索决策
  不只看到文件名。在设置 `projects.summaries_enabled` 之前一切保持关闭（新增需要
  重启生效的 `projects:` 键：`summary_max_bytes`（256）、`summary_model_name`、
  `summary_concurrency`（2）、`summary_queue_size`（32）、
  `summary_timeout_seconds`（60）；`config_version` 57 → 58）。启用后，上传或
  提升文档会入队一个尽力而为的后台任务：通过 `read_text_serving_path` 读取有界
  文本窗口，调用配置的模型一次，并把净化后的输出（剥离开头的 `<think>` 推理、
  解包、单行、字节上限）存到该行上。摘要以 ` — <summary>` 后缀出现在注入的
  `<documents>` 索引行上、`list_project_documents` JSON 的 `summary` 字段中，
  以及 `GET /api/projects/{id}/documents` 里；任何失败路径都让 `summary` 保持
  NULL，渲染与之前完全一致，摘要落地也不会改变文档架的顺序。有界工作池加有界
  队列限制在途的提供方调用；迁移 `0037_project_document_summaries` 新增可空列，
  不做回填。摘要文本是经 LLM 处理的不可信文档内容：它走与文档名相同的 user 角色
  瞬态通道，并在两个模型可见出口做标签中和。([#6581])

- **鉴权：** 运维可以停用一个账户，所有认证面都会拒绝它，同时该行——凭据、角色、
  OAuth 关联——原样保留，重新启用即可完整恢复被停用的内容。新增 `users.disabled`
  列（NOT NULL，服务器默认 `0`，迁移 `0036_user_disabled`）在全部四个认证面强制
  执行：密码登录在任何凭据比对之前即拒绝；JWT 会话解析返回
  `401 ACCOUNT_DISABLED`（新错误码），既有会话在下一次请求时失效；PAT 解析返回
  通用的 401，使该判定结果无法被当作 oracle；OAuth 开通返回 403 并附带联系
  管理员的信息，同时保留 IdP 关联。`SQLiteUserRepository.set_disabled` 是带最后
  活跃管理员保护的字段级串行化写入——被停用的管理员无法认证，因此无法自行恢复
  管理访问，而重新启用总是允许——凭据写入器从不写 `disabled`，因此过期的改密
  快照无法重新启用被停用的账户。`PATCH /api/v1/admin/users/{id}` 现在是部分
  账户更新（`system_role` 和/或 `disabled`）：出现的每个字段路由到各自的字段级
  写入器，空请求体返回 422，新增的最后活跃管理员 409 加入保持不变的 404/409
  映射。([#6566])

- **渠道：** IM 对话可以用 `/model <name>` 选择模型，以调用方可见的
  `GET /api/models` 列表校验（对用户自有的连接，是否在列表中同时充当鉴权检查）。
  该固定项写入线程元数据（`channel_model_name`），Gateway 重启后依然保留，并从
  下一条消息起就地生效——不同于 `/agent use`，后者必须新开对话，因为线程的
  检查点谱系属于其原始智能体。固定项在 Gateway 配置合并之后仍然胜出：由于
  `merge_run_context_overrides` 用 `setdefault` 复制运行上下文，只在那里携带的
  固定项会悄悄输给会话配置的模型，因此 `_apply_explicit_model_choice` 对全部
  三个载体做归一化；与任何显式请求的模型一样，固定项也优先于 Custom Agent
  配置的模型。不带参数的 `/model` 通过一个镜像运行合并顺序的解析器报告生效
  模型及其来源（会话层级 default → channel → user，`context` 载体胜过
  `configurable`，两个会话配置载体都会扫描）；`/model default` 清除固定项；
  `/models` 在页脚注明它；Telegram 注册该处理器；`"model"` 加入斜杠技能保留名
  契约（后端 `slash.py`、`contracts/slash_skill_contract.json`、前端
  `slash.ts`）。固定项查询会降级而不是让消息失败：状态查询失败时报告
  `Current model: unknown`，复用线程上的瞬时固定项预加载失败不再把一次普通聊天
  变成千篇一律的“An internal error occurred”回复。([#6534])

- **MCP：** `list_background_tasks` 接受可选的任务 `status` 参数，智能体可以找出
  失败的任务或等待输入的任务，而不必只在最近或活跃任务组成的截断列表里筛选。
  该过滤在 SQL 中应用，然后返回最近 20 条匹配；可与 `active_only` 组合；省略时
  保持既有行为，包括运行时的 user/thread/incarnation 隔离。Gateway 列表端点也
  接受经校验的 `status` 与 `active_only` 查询参数，在其既有 limit（默认 50，
  范围 1–100）之前应用；未知状态返回 422。([#6527])

- **社区工具：** 新增 You.com 作为可选启用的 `web_search` 提供方
  （`deerflow.community.youcom`）。未配置 API key 时调用免费的无密钥端点
  `https://api.you.com/v1/agents/search`；设置 `YDC_API_KEY`（或工具的 `api_key`
  配置）则切换到 `https://api.you.com/v1/search` 的完整 Search API，并携带
  `X-API-Key` 请求头——端点与请求头总是同时选定：无密钥端点会拒绝认证头，而过期的
  密钥绝不能发往该端点。两个端点返回相同的响应体，因此一个归一化器即可覆盖两者：
  `web_search` 返回 `{title, url, snippet}` 结果，其中 `snippet` 拼接 You.com 每页的
  `snippets` 数组（新闻条目回退到 `description`）；合并后的列表以 web 结果优先，并
  裁剪回 `count` 条，因为 You.com 按每个板块应用 `count`。该提供方作为无需密钥的
  选项加入 `make setup` 的搜索选择器，并进入 `make doctor` 的免费提供方列表，其
  请求携带可识别 DeerFlow 的 `User-Agent`。不新增依赖；现有用户的默认行为不变。
  ([#6515])

- **鉴权：** 新增 `ActivationDecisions`，一种在构造时强制约束的异步决策批量类型，
  封堵“未命中即回退同步”这一族故障。此前的异步决策映射只是普通 `dict | None`，
  异步路径上的逐步未命中会从工作线程静默回退到同步 `authorize()`——对事件循环亲和
  的提供方这是错误的 API，且在 `fail_closed: false` 下提供方错误会把拒绝翻转成
  放行。已覆盖的名称返回批量决策；未命中按所配置的提供方错误策略处理（fail-closed
  拒绝、fail-open 放行），并发出指名技能的醒目警告，绝不触碰提供方；`None` 仍是
  同步链的信号；空候选集产出空批量而非 `None`，因此意外的消费者名称仍按策略失败。
  `get_or_none` 让发布方区分“未覆盖”与 `False`。两个 `_activation_allowed` 辅助
  函数（`SkillActivationMiddleware`、`SkillToolPolicyMiddleware`）、它们的收集器和
  渲染决策发布方都迁移到该类型；同步链行为不变。([#6508])

- **jina：** 为 Jina 网页抓取提供方新增可选启用的进程内请求准入预算。重试、
  `Retry-After` 和响应大小控制此前已经存在，但并发调用者仍能在没有任何共享在途上限
  的情况下进入 HTTP 传输。新增 `request_admission` 设置，限制活跃物理 HTTP 尝试的
  最大数量、限定 FIFO 等待队列的长度并限制最长排队等待；该功能在显式配置之前保持
  关闭，策略在同一进程内的所有 Jina 调用者、线程和事件循环之间共享，且一旦启用即
  被冻结（更改需重启进程）。许可在 HTTP 请求、响应消费与响应流关闭期间持有，在
  重试退避与可读性抽取之前释放，并在每次重试时重新获取；队列已满、等待到期、取消
  和跨事件循环唤醒都会释放许可，既不泄漏、也不把本地准入失败计入重试，排队时间
  消耗原始的重试预算。面向模型的 `web_fetch` schema 不变。([#6489])

- **serper：** 为 Serper 网页与图片搜索新增可选启用的有界瞬时重试。新增
  `max_retries`（默认 `0`，最大 `3`）和 `retry_budget_seconds` 设置；未配置时搜索
  仍为单次尝试。重试只覆盖连接错误、502/503/504 响应，以及携带有效 `Retry-After`
  的 429；认证错误、永久性状态码、读写超时和无效 JSON 仍为终态。原始查询、时间
  范围、域名过滤、请求体和 API key 在各次尝试间保持不变，公开的工具参数 schema 也
  不变。HTTP 日期格式的重试响应头按严格方式解析，包括合法的 asctime 日期。
  `retry_budget_seconds` 约束的是是否再安排一次尝试，而非已在途的请求；启用重试
  可能消耗额外的 Serper 配额。([#6456])

- **记忆：** 工具模式的智能体现在可以用 `memory_get(fact_id)` 按 ID 直接读取已知
  事实，经由 `MemoryManager.get_memory` 从当前运行时的用户与智能体范围返回一条
  完整事实。缺失与超出范围的 ID 返回同样的未找到错误，不支持的读取方式和具名智能体
  范围会被拒绝；ID 未知时搜索仍是入口。该工具以静态指引注册，并更新了 README 与
  模块文档；中间件模式不变，实现从既有的范围化记忆文档中选取事实，而不是新增存储层
  的点读。([#6443])

- **examples：** 扩展示例中间件现在汇总工具调用的结果与耗时。同步和异步调用都在
  现有的 `TOOL_VISIBLE` 边界处被观测，stats 响应在现有字段之外新增固定的
  `tool_outcomes` 计数器，以及 `tool_duration_samples` 和
  `tool_duration_total_ms`。下游处理函数仍只调用一次，其结果或异常原样传播：
  返回的错误消息计为 `returned`，逃逸的 graph 中断计为 `raised`，取消
  （`asyncio.CancelledError`）计为 `cancelled`。任务统计只在收尾时合并一次，
  重复的 stop 不再把任务总计翻倍；结果计数器与耗时样本在同一把锁下一起更新。
  ([#6430])

- **子智能体：** 持久化子智能体批次新增有界的同线程结果查看。在启用持久化批次
  工具时，`read_batch_result` 读取当前用户在当前线程名下的一个稳定条目位置；
  模型参数无法选择其他用户或线程，私有提示词、执行上下文和租约字段都被排除。
  结果文档携带已存储的报告、执行/错误状态以及相互独立的验收标准与裁定，按有界
  窗口返回（默认 4,000 字符，可请求的最大 8,192，完整转义响应在 10,000 以内），
  支持按精确字符偏移续读并带内容修订号；完成、重试或取消状态一旦变化即返回
  `restart_required`，不会混用两次尝试；窗口先拼接、再解析文档。该工具已接入
  Gateway 装配和显式 SDK 运行时绑定；批量结果仍走经授权的 JSONL 导出。
  ([#6416])

- **子智能体：** 持久化的知识研究结果现在会保留其 RAG 证据。成功的条目在租约
  围栏的成功结果事务中，把一份有界的 `result_artifact.knowledge_sources` 快照
  与报告一起存储，因此所有者可以把 `#knowledge-<id>` 引用解析回原始完整摘录、
  来源 ID 和数据集/文档/分块定位符，并通过现有的按所有者与线程授权的
  `results.jsonl` 导出分页浏览，即使经历 Gateway 重启或提供方内容变更也不受
  影响。只选取受上限约束的报告中由完整引用引用到的已捕获 RAGFlow 来源，包括
  由委派 `task` 转发的来源；快照在报告上限之外另受
  `subagent_batches.max_result_chars` 单独限界，被跳过的摘录通过
  `omitted_count` 上报。迁移 `0033_batch_result_artifact` 新增该可空列；legacy
  结果导出 `result_artifact: null`，失败、取消和被取代的尝试不发布任何内容，
  显式重试会清除先前的快照。精简的条目与进度响应以及批次面板预览不包含该
  快照。([#6413])

- **向导：** Opper 加入安装向导的 LLM 提供方列表，与 OpenRouter 并列。Opper
  （opper.ai）是一个托管在欧盟的 AI 网关，通过一个 OpenAI 兼容 API 提供 50+
  家提供方的 700+ 个模型；该条目使用 `langchain_openai:ChatOpenAI`，指向
  `https://api.opper.ai/v3/compat`，环境变量为 `OPPER_API_KEY`。模型使用
  Opper 的裸模型 ID：`claude-sonnet-4-6`（默认）、`gpt-5.5`、
  `gemini-3.8-flash` 和 `gpt-5.4-mini`。([#6399])

- **鉴权：** RBAC 提供方中配置的自定义角色现在可以通过管理 API 分配给已认证
  用户。`User.system_role` 此前在 API 层被限定为 `Literal["admin", "user"]`，
  因此 YAML 中可声明的角色对真实 Web 用户不可达，尽管数据库列本就存储普通
  字符串；现在它接受任意非空字符串，空字符串仍被拒绝，因为它会静默落到
  `default_role`。`RbacAuthorizationProvider` 新增的 `known_roles` 属性与
  Gateway 的 `assignable_role_names()` 共同定义可分配集合：内置角色
  （`admin`/`user`）加上提供方配置的角色名；对没有可枚举角色面的自定义
  提供方，则仅内置角色。仅管理员可用的 `/api/v1/admin/users` 路由列出用户及
  其系统角色，并通过 `PATCH /{user_id}` 分配角色——未知角色名返回 `422`，
  用户不存在返回 `404`，最后一名管理员不能被降级（`409`，防止引导期锁死）。
  执行逻辑不变：分配只改变主体携带的角色；`@require_permission` 守卫与提供方
  裁决仍是唯一的执行点。([#6382])

- **jina：** Jina web fetch 新增可选的响应字节预算。该工具此前先缓冲完整响应，
  再抽取文章并截断最终 Markdown，因此输出上限并不约束抽取之前消耗的内容。
  新增的可选 web_fetch 配置键 `max_response_bytes` 流式读取按内容解码后的
  字节，恰好接受到上限为止，超限即停止并关闭响应、返回不含正文的 Error——
  绝不部分成功、绝不抽取超限内容、绝不因大小失败而重试。省略或为 null 保持
  现状；启用时取值必须为正整数（不含布尔值）。该上限适用于任何响应状态并按
  响应重置；文本编码、代理/认证配置、工具 schema、最终输出截断、取消与既有
  重试期限均保持不变，文档也说明它并不硬性约束进程内存、HTTPX 解压器分配或
  线上字节带宽。([#6373])

- **jina：** Jina 网页抓取在现有尝试次数与总时长限制内遵循提供方指定的
  `Retry-After` 恢复。启用重试时，HTTP 503 上有效的 `Retry-After` 决定等待时间
  （缺失或格式错误的提示仍用带抖动的退避）；HTTP 429 只在携带有效恢复提示时才
  重试，否则原样返回错误。接受的提示涵盖非负整数秒与 HTTP 日期（含过时写法），
  过期日期和超长延迟都会被妥善处理，不会退化为提前重试。客户端等待本地节奏与
  服务端下限中的较大者；当所需等待无法纳入剩余预算时，直接返回最后一次 HTTP
  错误、不再发起请求。默认单次尝试、取消、代理设置、无提示重试和面向模型的
  工具 schema 均不变，不新增配置字段或依赖。([#6352])

- **智能体：** 自定义 Agent 定义现在可以打包为可移植包分享。Gateway 导出带版本的
  `deerflow.custom-agent` JSON 包，内含可移植的 Agent 定义与 SOUL；导入在生效
  用户配置的文件或 SQL 存储中创建该 Agent，可选本地重命名，校验格式、版本、
  名称与模型，拒绝未知字段，名称冲突时返回 `409` 而不是覆盖。包会保留模型、
  工具组、MCP、技能、知识、子智能体、推理与记忆策略设置，刻意排除记忆内容、
  对话、凭据、运行时状态以及运维方持有的 GitHub installation 绑定。智能体画廊
  新增“导入 Agent”（带重命名对话框）与每张卡片的“导出 Agent”下载，中英文文案
  齐备；文档记录了交换契约与安全边界。([#6127])

- **智能体：** `history_search` 工具现在返回以命中为中心、带源偏移的摘录，而不是
  匹配源的前 600 个字符，位于偏移 5000 的关键字不再让调用方去读无关的开头文本。
  每个结果携带 `excerpt_start` 与 `excerpt_end`，即可读源上从零开始、左闭右开的
  Unicode 字符偏移（`source_text[start:end] == excerpt`），`excerpt_start` 可直接
  传给 `history_read`。摘录至多 600 个字符，围绕最早可定位的查询词命中构建，在
  源边界处平移；casefold 后的位置会映射回原始字符（包括改变长度的 Unicode
  折叠），归档源复用其已索引的 token 区间。`excerpt_match` 标志标记回退情形——
  完整命中无法定位或放不进摘录时返回源开头，但不暗示其中包含命中；重复的归档
  版本与活动/归档重叠的对齐方式与 `history_read` 选定的源版本一致（含其截断
  标志）。查询语义、排序、八条结果上限、角色过滤、源 ID、checkpoint 可达性与
  用户/对话隔离均不变；任务连续性默认仍关闭。([#6008])

- **search：** 新增可选的 Webz News Search 提供方，接入现有 `web_search` 接口与
  设置向导，取代此前 Webz 用户需要的独立 MCP 配置和提供方专用工具名。通过
  `WEBZ_API_KEY` 或工具级密钥配置，使用 HTTPS bearer 认证、30 秒超时、脱敏错误
  与常规取消传播，支持结果数量、发布日期、语言、国家、来源域名、情感与分类
  过滤（`time_range` 映射为 UTC 下界日期；显式 `published_from` 优先）。调用方
  显式指定的结果数量优先于配置默认值；规范化后的页面以 `returned_results` 报告
  数量，因为 Webz 自身的 `total_results` 以请求的 `k` 为上限，并不代表全库总数。
  格式错误的单条目会被跳过并只记录索引警告、保留有效文章；无效信封或全部无效
  的页面会被拒绝。web-search 步骤经现有 URL scheme 允许列表，从 Webz 的
  `{ query, returned_results, results }` 信封以及旧式数组渲染来源标题与链接，并
  跳过此前会在渲染时抛错的、缺少字符串标题和 URL 的条目。设置向导与 doctor
  集成、示例配置和 README 指引一并提供；默认提供方不变。([#5880])

#### 调度器

- **调度器：** 按需启用对话工具创建及管理属主绑定的定时任务，支持自动启动上限、
  每次执行的目标评估，以及 Agent 请求停止自身调度。目标未达成与自动暂停复用
  现有通知 outbox；明确备注和获授权的上次执行引用延续上下文，不增加 goal 状态。
  与这些工具是否启用无关：已有的定时、webhook 和 autonomous goal 运行现在可以接受
  已声明的低风险、可逆假设，并记录为 `relied_on_assumption`；交互式 goal 评估仍保持
  严格。goal 评估器的调用和 token 现在计入运行用量。([#6229])

- **调度器：** 定时任务的生命周期和上限规则在任务页面、REST 和对话中保持一致。
  在任务页面创建的任务也可以设置每次运行的目标、保险上限（`max_runs`、`end_at`）
  和新增的停止条件，并且会像对话中创建的任务一样检查目标、在条件满足时暂停自己的
  定时任务。停止条件保存在新增的可空列 `scheduled_tasks.stop_condition` 中（迁移
  `0031_scheduled_streak_boundary`，同时新增内部使用的 `unmet_streak_after_seq`
  计数边界），只在运行启动时附加到这次运行的消息里，不会写入保存的任务指令。恢复时
  从当前时间计算下次运行（不补跑），时间已过的单次任务不能直接恢复，并可携带可选的
  `{max_runs, end_at}` 请求体；保险上限已用完的任务重新启用时返回
  `409 limits_exhausted`，除非同一请求放宽了已用完的那项上限。暂停已结束的任务返回
  `409 task_finished`。未能检查目标不再计入、也不再清零连续 3 次未达成的自动暂停
  计数；修改目标、任务指令或停止条件，以及新增备注，会重新计数。当前 Gateway 进程的
  调度器未运行时新建任务返回 `409 scheduler_not_running`。任务响应新增
  `automatic_runs_used` 和 `active_run_status`；运行记录新增 `run_number`、
  `total_tokens` 和 `summary`；对话关联任务新增 `thread_relation`；`/api/features`
  新增 `scheduled_tasks`；手动触发返回 `outcome`、`existing` 和 `thread_id`。([#6378])

  **不兼容变更：** `/api/scheduled-tasks*` 的错误改为
  `{"detail": {"code", "message", "params"}}`，不再是字符串 `detail`。把 `detail`
  当作字符串读取的客户端需要改读 `detail.message`。路由权限产生的 403、FastAPI
  对格式错误请求体返回的 422，以及缺少对话存储时共用的 503 保持原格式。错误码列表见 `backend/docs/API.md` 和
  `contracts/scheduled_task_errors_contract.json`。

- **调度器：** 对话中现在可以 `update`（修改）和 `resume`（恢复）任务：任务 ID 和
  运行记录不变，校验规则和错误码与 REST 相同，`clear_fields` 可以取消目标、停止
  条件或保险上限；用户“满足条件就停”的规则作为单独的 `stop_condition` 传入。在某个
  任务的运行对话里，你发出的消息也能管理这个任务；定时运行本身仍只能暂停自己的
  定时任务。新任务默认使用 Web 应用通过 `context.client_timezone` 发送的浏览器时区
  （明确指定的时区优先；按间隔运行和带偏移的时间不需要时区；其余情况由智能体询问，
  不再默认按 UTC 处理）。工具结果改为精简、可 JSON 序列化的任务视图，使用本地时间
  （`next_run_local`、`now_local`），带有供 Web 卡片使用的 `display` 字段，`list`
  还会返回最近一次运行的结果；智能体不再向用户复述 ID、cron 表达式和 UTC 时间。
  试运行接受更自然的直接请求（如“先跑一次吧”“OK, run it now”），并返回
  `thread_id` 和 `existing`。定时运行的消息使用稳定的消息 ID，并带有由服务端维护的
  `deerflow_scheduled_origin` 元数据；新建的运行对话标题为“任务名 · 本地时间”；目标
  评估结果记录 `continuations`；主 Agent 提示词要求保存的任务文本和定时运行的回复
  使用用户的语言。只有 Gateway 的调度器在运行时才会提供这些工具。([#6378])

- **调度器：** Web 对话中，`schedule_task` 的结果显示为实时任务卡片（运行时间、
  停止条件和保险上限、结果去向，以及“立即试运行”、暂停/恢复和“查看任务”），卡片在
  可见时会跟随任务状态更新。定时运行的对话顶部显示一行“定时运行 · 任务 · 第 n 次”，
  任务指令默认折叠，不再显示自动发送的原始提示词；调度工具的步骤改为易读的文案；
  对话页头的“定时任务”按钮显示本对话的任务数，运行对话中则直接链接到所属任务。
  ([#6378])

- **调度器：** 定时任务页改为以列表为主：任务列表上方是状态标签和搜索，“新建任务”
  对话框可以新建、编辑和复制任务（含每次运行的目标、停止条件和保险上限）；详情页
  分为运行时间、何时停止、执行内容、对话中保存的备注和运行记录。每条运行记录显示
  第几次运行、一行摘要、目标结果、token 用量和“打开对话”链接，原始错误只在“详细
  信息”中显示。由智能体暂停、连续 3 次未达成目标而自动暂停、或因保险上限而结束的
  任务会说明原因，并提供“查看那次运行”“修改目标”或“延长上限”。`?task_id=` 可直接
  打开某个任务；调度器未开启时页面会说明。([#6378])

- **调度器：** Web 应用在对话请求中附带浏览器时区（`context.client_timezone`）；
  定时任务接口的错误按错误码显示为本地化文案，服务端原文只在“详细信息”中显示；
  中英文界面统一使用一套定时任务用语（定时任务、运行、智能体，标签中不再出现
  `lead_agent`）。未命名对话以及“定时任务”“智能体”面包屑也会跟随界面语言。([#6378])

- **调度器：** 定时运行的执行位置现在在任务所有者之间公平分配。新增配置
  `scheduler.max_concurrent_runs_per_user`（默认 `2`，设为 `0` 即关闭，且不会超过
  `max_concurrent_runs`），限制同一所有者同时处于启动中或运行中的定时运行数量，
  手动“立即运行”也计算在内；它与全局上限在同一次原子领取中、持有同一把数据库锁时
  检查。无论是否设置这一上限，等待队列都按所有者轮流取出：已达上限的所有者在批量
  上限生效前就被排除，因此一个人积压的运行不会再把别人的运行挤出本轮批次。同一
  对话内的先进先出顺序，以及同一所有者内部的顺序都保持不变。等待超过
  `scheduler.queue_timeout_seconds` 的运行会被跳过，运行记录显示“已跳过：等待空闲
  位置的时间过长”。([#6393])

  **行为变更：** 默认情况下，同一所有者同时最多运行 2 个定时运行（此前最多为
  `max_concurrent_runs`，默认 3）。设置 `scheduler.max_concurrent_runs_per_user: 0`
  可恢复原来的行为。

- **调度器：** 在对话中创建的调度由智能体暂停（停止条件已满足）、在连续 3 次未达成
  目标后被自动暂停，或已结束（`max_runs` 次运行全部完成、已过 `end_at`，或单次任务
  已运行）时，会为该对话记录一条持久的生命周期事件；它与状态变更在同一个数据库事务中
  提交，进程崩溃或租约失效后的恢复也不会重复记录。新增
  `GET /api/threads/{thread_id}/scheduled-task-events` 列出这些事件（含任务标题快照、
  停止条件、运行序号和最后一次运行的结果）；删除任务后事件仍保留，删除对话时一并删除。
  事件名称固定在 `contracts/scheduled_goal_notes_contract.json`（版本 3）中。迁移
  `0032_activity_and_task_events` 新增这张表，以及后续改动要用的运行来源和已读状态
  结构；已有运行的 `runs.origin_kind` 保持为 NULL。([#6393])

- **调度器：** 定时任务的 IM 通知改为如实、按用户语言、可单独读懂。每次执行最多发
  一条消息，由结束处理的观察者在记录执行结果的同一个事务中入队：由智能体暂停
  （新增 `task_stopped`）、自动暂停（合并为一条，不再分别发“目标未达成”和“已暂停”）、
  任务已结束（新增 `task_finished`：`max_runs` 次运行全部完成或已到 `end_at`），
  否则是这次运行本身的结果；暂停或结束的消息仍会说明最后一次运行的情况。只有支持
  主动推送的应用（目前是企业微信）会收到通知：新增的 `app/channels/capabilities.py`
  为每个提供方声明 `proactive_notifications`（并补上缺失的 `qq` 条目），
  `GET /api/channels/providers` 返回该字段，其它提供方不再写入 outbox。消息包含任务
  标题、发生了什么、智能体有回复时附上与任务页一致的一行运行摘要（已脱敏），最后是
  “在 DeerFlow 的定时任务页查看详情。”，不含 ID 和链接；语言取任务所有者在网页界面中
  选择的语言（新增用户偏好 `locale`，`en-US` 或 `zh-CN`），未设置时用新增的
  `channel_connections.notification_locale`（默认 `en-US`）。不新增公网访问地址配置：
  多数部署运行在 localhost 或内网，链接在收到消息的手机上打不开。([#6393])

  **行为变更：** 进程崩溃或租约失效后恢复的执行现在会通知一次（以前不通知）；每次执行
  只发一条消息，不再分别发送“目标未达成”和“已暂停”；智能体暂停和任务结束现在会通知；
  通知文案已更改，不再显示任务或运行 ID。已为不支持主动推送的提供方排队的旧消息会
  直接落为 `failed`，不再重试。

- **前端：** 服务端创建的对话现在会标明来源以及是否有新内容。在侧边栏和“对话”页中，
  定时运行显示时钟图标（“定时运行”），IM 对话显示对应应用的图标（“来自飞书”），GitHub
  对话显示 GitHub 标志，扩展创建的对话显示拼图图标。打开之前，标题后会有一个未读圆点
  （当前打开的对话不显示；读屏读作“{标题}，未读”）。新建或有变化的服务端对话会在 15 秒内
  出现，无需刷新；打开后所有设备上的圆点都会消失，定时运行在当前打开的对话里更新时也会
  保持已读。Gateway 不提供对话活动（内存持久化）时不会轮询。([#6393])

- **前端：** 创建定时任务的对话里，任务暂停或结束时会多出一行说明（“发布清单 已由智能体
  暂停。停止条件已满足：……”“……已自动暂停：连续 3 次未达成目标。”“……已结束：5 次运行
  已全部完成。最后一次运行出错了。”“……已运行。”），位于它之前那轮对话的末尾，带有时间
  和“查看那次运行”或“查看任务”。任务状态变化后无需刷新即可出现，删除任务后仍会保留。
  “设置 → 渠道”和侧边栏的渠道列表会标明每个应用能否收到定时任务通知（企业微信“会发送
  到这里”，其他应用“此应用暂不支持”）。([#6393])

- **调度器：** 网页端会让账号的 `locale` 偏好始终与界面语言一致（使用会话认证登录后、
  以及每次切换语言时写入），定时任务的 IM 通知因此使用用户在 DeerFlow 中看到的语言；
  关闭认证时不写入，改用 `notification_locale`。执行记录里排队中的运行现在显示
  “正在等待空闲位置”。服务端创建的对话所需的前端基础能力也在此加入：根据
  `deerflow_origin` 判断来源（IM 提供方名称已本地化，仍识别 `channel_source` 和旧的定时
  运行对话）；活动轮询只在服务端发起的对话有变化、或在其他设备上读过对话时才重新拉取
  对话列表；防抖的已读标记；以及每个对话的定时任务生命周期事件和它们在对话中的位置。
  ([#6393])

- **调度器：** 任务页显示对话创建任务的每次执行目标和结束条件。执行记录显示目标
  是否达成（含依赖已声明假设的情况）；未达成的执行以中性样式显示可读的原因，不再
  按执行错误标红显示原始代码；请求停止调度的那次执行会被标出。任务详情里由 Agent
  停止、自动暂停和目标未达成写入的信息按界面语言显示；目标未达成和自动暂停的 IM
  通知改为用文字说明原因。没有目标的任务显示不变；没有 API 变更。([#6326])

- **调度器：** 定时任务现在可以按标题或 prompt 搜索。此前找一个任
  务只能逐个扫标题或打开详情读 prompt。现有过滤器上方新增的搜索框
  会匹配两个字段中任一的字面子串（先去首尾空白、大小写不敏感，包括
  中文），并与状态/类型过滤器及 thread 范围组合生效；清空搜索会保
  留其余过滤器；无匹配时任务操作会隐藏并给出本地化提示。完全运行在
  既有已鉴权的列表响应之上——没有 API 变更。([#5355])

#### 智能体与运行时

- **上下文：** Gateway 运行请求接受受上限约束的 `context.client` 名称、能力标志与
  偏好。主智能体通过临时的 user 角色 `<client_context>` 块接收经过净化的不可信提示，
  用于选择输出格式；这些提示不授予权限，也不写入检查点或运行配置回显。启用 PII
  脱敏时，该块同样会被脱敏。([#7051])

- **沙箱：** 为受管的异步 AIO 运行与原生子智能体新增默认关闭的 `sandbox.prewarm`，
  让经授权的沙箱获取与首次模型响应并行。现有执行租约持有并排空尚未完成的获取操作；
  直接使用 SDK 的图及其他提供方仍按需获取。生命周期基准现在会区分真实的资源清理、
  并发压力与成功测量结果。([#6998])

- **验收：** 为委派任务与批次新增 `file:<path> csv-columns:["id","name"]` 条件。
  通过已授权且有界的读取，按任意顺序精确检查必需表头名称；格式错误的表头判为失败，
  无法获取或不完整的证据保持未验证，不校验数据行。([#6714])

- **智能体：** 新增已配置工具组目录，以及自定义智能体的三态工具访问控制。保留已
  不可用的选项以供移除，只提交实际修改的字段，避免覆盖并发发生的设置变更。([#6630])

- **目标：** 对话中达成的目标现在会记录在线程上，历史接口的最新一条也会保留目标状态。
  评估器判定目标达成时，清除目标的同一个 checkpoint 会写入新的 `goal_outcome` 通道：
  目标原文、设置和达成的时间、已用和允许的续跑次数、评估理由、`relied_on_assumption`
  以及判定所依据回复的 id。之后任何一次目标写入都会删除它，定时任务的目标不写这条
  记录。客户端无法写入：`POST /state` 或非内部的运行输入携带 `goal_outcome` 时返回
  400。`POST /api/threads/{thread_id}/history` 的最新一条现在带上激活的 `goal` 和已
  达成的 `goal_outcome`，停下的目标不会再在运行结束或刷新页面后从 Web UI 消失；其余
  条目不变。从较早一轮分支出的对话不会再带回那一轮没有的目标或达成记录。
  `contracts/thread_goal_contract.json` 固定了停止代码、检查失败代码、达成记录的
  字段、历史头字段和主机自写的原因文本。([#6556])

- **网关：** 服务端替你创建的对话无需刷新即可被发现。由定时任务、IM 渠道、GitHub
  智能体、扩展或 MCP 通知发起的运行，现在带有服务端维护的
  `metadata.deerflow_origin`（`{kind, provider?, namespace?}`，由新增的
  `contracts/thread_origin_contract.json` 固定），并冗余写入 `runs.origin_kind`；
  为这类运行新建的对话也带同样的标记。客户端无法设置它：创建、修改对话以及发起运行时
  都会去掉客户端传入的副本。新增的 `GET /api/thread-activity` 基于现有的运行变更时钟
  分页读取调用者的运行变化，只返回因服务端发起的运行而变化的对话，并附带每个用户的
  `read_version`；空闲轮询只需一次索引查找。`POST /api/threads/{thread_id}/read`
  按用户保存只增不减的已读位置，对话搜索结果新增 `unread`。只有调用者自己的服务端
  发起的运行才会让对话变为未读；交互式运行、共享对话中其他用户的运行以及升级前的
  运行都不会。`GET /api/features` 返回 `thread_activity.available`（仅 SQL 持久化
  可用）。([#6393])

- **上传：** 为 `list_uploaded_files` 发现工具新增稳定的光标分页。
  当同一批过滤条件匹配到超过 100 条历史上传时，
  该工具此前只能返回第一页，智能体没有任何续页途径。现在可选的
  `cursor` 输入与 `next_cursor` 输出可以翻过默认页大小 20（最大
  100），按纳秒级修改时间降序排序，并以确定性的原始文件名作为并列
  决胜。令牌绑定到运行时解析出的 user/thread、
  规范化后的过滤条件、当前 run 的排除项以及普通文件元数据；
  格式非法或已失效的续页会返回受控的重启指示，
  告知客户端丢弃先前收集的页。`total_count`
  仍覆盖全部过滤匹配项，且不涉及任何新的依赖、存储层或 HTTP
  端点。([#5570])

- **智能体：** 中间件声明的工具现在在每条组装路径（主 Agent、原生子智能体与内嵌
  客户端）上都受 Layer-1 工具授权约束。LangChain 会在宿主显式列表过滤*之后*才把
  各中间件的 `tools` 合入绑定工具集，因此扩展贡献的工具或 plan mode 的
  `write_todos` 这类声明此前完全绕过了 `tools` 策略。现在每次构建都会从组装后的
  中间件栈收集声明，只对普通流程从未裁决过的名字做决定——并以该流程的裁决为种子，
  构建级被拒的名字（包括提供方失败时的 fail-closed 拒绝）保持拒绝——再在独立的
  状态保留副本上收窄中间件栈，不会改动调用方持有的中间件实例。**行为变化：** 在
  `authorization.enabled` 且显式 `tools` 策略不允许 `write_todos` 时，plan mode
  构建不再绑定 `write_todos`，`TodoMiddleware` 也随之停止注入 todo 系统提示与
  未完成 todo 的完成提醒；内置 RBAC 默认（缺少工具策略 = 不限制）不变，关闭授权
  的部署也不受影响。Layer 2 现在还把宿主解析的工具来源写入
  `AuthzRequest.context["tool_provenance"]`，并把基础设施豁免（生成的
  `tool_search` 辅助工具）绑定到宿主创建的具体工具对象而非其名字，同名的外来工具
  不再能继承该豁免。([#6105])

- **智能体：** 自定义智能体现在可以在智能体设置中持久化默认知识
  scope，让专用智能体每次对话都从自己的语料库开始，而不是全部
  operator 批准的知识库。当新回合未给出显式选择时——包括没有
  composer 选择器的调用方——网关准入会应用保存的默认值；
  显式的按消息选择仍然优先，选择全部知识库会清除该绑定，
  重新生成/续跑则保留来源回合已接受的 scope。这只是默认值，
  不是访问控制策略：operator 允许列表与数据集可用性仍然生效。
  ([#5579])

- **配置：** 运维者现在无需改源码即可叠加核心系统提示词。
  `lead_prompt_overlay.prepend/append` 环绕装配后的 lead prompt，
  `subagents.agents.<name>.prompt_overlay` 扩展内置与配置的子智能体
  提示词而不改动共享注册表，DeerMem 的
  `memory.backend_config.prompt_prepend/prompt_append` 则扩展渲染后
  的记忆更新系统消息。空叠加保持提示词字节不变，叠加文本按字面
  处理，因此在运维者主动启用之前，默认行为与现在完全一致。
  ([#5794])

- **代理：** 工具产生的文件路径、URL 和任务 id 现在会记录为短的稳定产物句柄
  （`art_xxxxxxxx`），在上下文压缩后仍然有效，模型不再因为早期工具消息被摘要而
  丢失或编造确切引用。每个线程在 `ThreadState.tool_artifacts` 中维护一个有上限
  的注册表并投影到模型的隐藏持久上下文块；工具参数里出现的句柄——裸写、反引号
  包裹或嵌在 dict/list 参数里——都会在工具执行前解析回真实引用，未知或已过期的
  句柄会让这次调用失败而不执行工具。新增 `tool_artifacts` 配置段（`enabled`、
  `max_entries` 默认 100、`detect_refs_in_text`、`inject_model_context`、
  `resolve_handles_in_args`）分别控制各环节，默认全部开启。句柄是 agent 局部
  的：`task` 参数会把父级句柄解析成具体引用，委派报告也必须返回具体引用。聊天
  时间线的工具调用步骤会为每个捕获的产物显示徽标，SSE `values` 快照新增附加的
  `tool_artifacts` 键。([#4929])

- **上下文：** `history_search` 新增可选的 `role` 参数（`user`、`assistant` 或
  `tool`）。该搜索跨所有角色最多返回八条结果，当调用方要找用户早先的一条纠正
  时，重复出现的 assistant 讨论或工具输出可能先把名额占满。角色过滤在八条上限
  之前作用于活跃与已归档消息，使用归档记录中已有的角色字段；省略或传 null 保持
  原有的全角色搜索，返回结果中的角色仍是 `human`/`ai`/`tool`，未知角色返回
  错误；不涉及存储迁移，`history_read` 也没有新增参数。([#5927])

- **子代理：** 委派任务现在可以选择 JSON 语法验收标准
  `acceptance_criteria=["file:../outputs/report.json json-valid"]`，`task` 和
  `batch_task` 均可使用。此前委派产生的 `report.json` 可能非空却不是合法 JSON，
  而既有的"存在"与"非空"检查无法区分这种情况。该标准在完整 UTF-8 JSON 且不超过
  50,000 字节时成立；完整但非法的 JSON、空文件和 `NaN`/`Infinity` 不成立；缺失
  文件在确认不存在时判负；超大文件、读取不完整或不可用、解析器资源受限仍为
  `UNVERIFIED`。本地读取是有边界的二进制读取；远端读取保留全新 shell、绝对路径
  工具、普通文件与目录包含检查，经 base64 信封最多传输 50,001 字节，没有无界的
  `read_file` 回退——远端工具不支持时保持 `UNVERIFIED`。顶层标量、重复键和语法
  合法的大数字允许；UTF-8 BOM 会被拒绝。只查语法——不做 schema 或业务字段
  检查；既有标准与判定语义不变。([#5947])

- **网关：** 多进程启动门控现在除了 `GATEWAY_WORKERS > 1`，也会在显式
  `deployment.multi_instance: true`（或 `DEER_FLOW_MULTI_INSTANCE=1`）时触发。
  worker 数变量只能看到一个进程树，因此拥有多个单 worker Pod 的 Kubernetes
  Deployment 此前能通过全部检查，而每个 Pod 的启动孤儿调和会在每次滚动更新时把
  其他 Pod 的无租约运行误判为已崩溃。两条路径都要求 Postgres、
  `run_events.backend: db`、`run_ownership.heartbeat_enabled: true`，现在还要求
  Redis stream bridge，并拒绝显式 `sandbox.ownership.type: memory`、进程本地的
  浏览器工具以及未设置 `scheduler.multi_instance` 的调度器。智能体存储分叉警告、
  入站 webhook 去重警告与微信扫码登录守卫都遵循同一声明。**行为变化：**
  `GATEWAY_WORKERS > 1` 且使用 memory stream bridge 时不再启动；请配置
  `stream_bridge.type: redis` 或 `DEER_FLOW_STREAM_BRIDGE_REDIS_URL`
  （docker-compose 与 Helm chart 已自动注入）。([#6328])

- **开发：** 新增 `scripts/dev_multi_instance.sh`（`make dev-multi`、`make dev-multi-check`、
  `make dev-multi-down`），在本机把两个 Gateway 作为一个多实例集群运行：回环地址上的
  临时 Postgres 与 Redis 容器，Gateway A（8001 端口）与 Gateway B（8011 端口）共享同一
  `DEER_FLOW_HOME` 以及生成的 `AUTH_JWT_SECRET`、`DEER_FLOW_INTERNAL_AUTH_TOKEN` 与
  `DEER_FLOW_CREDENTIALS_KEY`，各自使用独立的 DeerMem 检索索引，并可选在 2027 端口启动
  轮询 nginx。配置取开发者自己的 `config.yaml`（或 `config.example.yaml`），叠加多实例
  启动门控要求的设置；门控拒绝的设置会被修改并逐项提示，配置中引用的 checkpointer、Redis 端点、
  DeerMem 与 blob 数据目录以及本地 AIO 沙箱容器名前缀都会被重定向到 harness 内部（非 DeerMem 的
  记忆后端按原配置使用）。容器带有所属状态目录的标签，删除时连同其匿名卷一并
  移除；`up` 中途失败会拆除已启动的部分。`check` 自动执行可脚本化的跨实例
  检查：就绪探针、共享会话与内部令牌、线程/上传/产物可见性、技能开关、nginx 负载均衡，
  以及跨实例的 SSE `Last-Event-ID` 续接。详见 `backend/docs/CONFIGURATION.md` 的
  “Local two-Gateway harness”一节。 ([#6613])

- **配置：** 新增 `DEER_FLOW_ENV_FILE`，在后端启动时选择一个显式的 UTF-8 dotenv 文件，配置
  加载、认证启动和调试入口共用；相对路径以后端进程工作目录解析，已有进程环境变量保持
  优先，选择为空、缺失、不可读或编码无效时直接报错而不回退。不设置时保持默认 dotenv 发现；
  当 `PYTHON_DOTENV_DISABLED` 禁用加载时，显式选择会报错。([#6227])

- **智能体：** 运行事件携带每次 LLM 调用的遥测：`llm.ai.response` 元数据新增可选键，包括
  LangChain run id、调用方类别（`lead_agent`、`middleware`、`subagent`、`fallback`）、
  provider、模型、停止原因、provider 上报的 token 数和渲染后的请求大小；`llm.error` 携带
  同样的身份信息加 `error_type`；摘要中间件会发出 `middleware:summarize` 事件，标记摘要器
  输出与既有 `summary_text` 完全相同的情形。仅为观测：提示词、请求与 token 统计不变，所有
  遥测辅助逻辑失败时只记日志。([#6236])

- **上下文：** 当完全相同的摘要提示词此前已产出与现有摘要逐字节一致的
  结果时，压缩会跳过摘要器 LLM 调用。中间件维护一个有界缓存，以渲染后的
  提示词加上有序的模型候选列表为键，只缓存首个候选模型返回与当前摘要一致
  结果的提示词；因此回退候选产出的未变化结果不会进入缓存，也就不会抑制
  对失败的首选模型的重试。复用还要求当天的前一条摘要与缓存输出一致，缓存
  出错则回退到正常生成。`middleware:summarize` 日志事件新增
  `llm_call_skipped` 与 `skip_count`。([#6318])

#### 记忆

- **记忆：** 跨会话记忆新增 `user.cognitiveStyle`，用于沉淀稳定的
  协作偏好（响应结构、详略程度、纠错方式）。它与 `personalContext`
  及任务技能分开存储、分开注入，因此“先给结论”这类协议不再在
  `max_injection_tokens` 预算下与项目事实争抢名额。旧版
  `memory.json` 文件在加载时会被规范化，`<memory>` 注入新增一行
  `Thinking Style:`（外加可选的 `category: cognitive` 事实），该字
  段可在设置 → 记忆中编辑，并通过 Gateway 记忆 API 暴露。
  ([#3182])

- **记忆：** sample-memory 加载器现在可以批量加载已注册用户。此前
  它写入旧版共享记忆路径，而已认证用户读取的是按用户隔离的存储，因
  此加载即使成功，设置页仍显示没有任何记忆。
  `scripts/load_memory_sample.py` 现在要求 `--target PATH` 与
  `--all-users` 二者恰好给出其一；`--all-users` 会从所配置的持久化
  数据库枚举已注册用户，并在替换前备份每个用户的既有记忆。非持久化
  数据库模式会被拒绝。([#4066])

- **记忆：** 记忆搜索与注入现在可以按词汇相关性为候选排序，而不是
  只看置信度。仅按置信度注入可能让与当前任务无关的事实排在有用事实
  之前；可选开启的 `retrieval_relevance_enabled`（默认 `false`）将
  IDF 加权的查询覆盖率与置信度混合打分，在 `top_k` 之前先做类别过
  滤，并可让选择更加多样——不引入 embedding、向量存储，也不改动持
  久化格式；分词器无需新增依赖即可处理 CJK 二元组。旧版
  `get_context` 实现继续可用。([#5251])

- **记忆：** 为用户记忆摘要存储新增可选的容错型
  `MarkdownMemoryStorage`（`memory.storage_class: markdown`）。
  损坏或写入不完整的文件不再抛出 `MemoryStorageCorruption`
  并令智能体崩溃：Markdown 摘要通过一个无损的围栏式 `memory-json`
  块来理解，并提供尽力而为的结构化回退，普通 JSON 仍可正常加载。
  磁盘上的 JSON 格式与 JSON UI 均未变化，
  写入仍是有日志（journaled）保护的 JSON——
  本次只提供读取路径的容错；完整的 Markdown
  写入路径留待后续。([#5545])

- **记忆：** 新增确定性的 DeerMem 作用域隔离基准，位于
  `backend/scripts/benchmark/deermem_scope_isolation`。可选的
  validate/run/report 工作流会检验生命周期持久性、并发修正，
  以及智能体与用户记忆作用域之间的隔离，
  且不改变任何运行时记忆行为。([#5564])

- **内存：** 内存管理 API（读取、重载、状态、导入/导出、清空和单条事实增删改）
  新增可选的 `agent_name` 参数，指定后只作用于该 agent 的内存分桶，从而可以独立
  地查看和维护各自定义 agent 的记忆。省略该参数则保持既有行为：读取和导入用
  默认分桶，清空仍然作用于整个用户。参数按字母/数字/连字符校验（否则 422），
  且后端必须声明 `supports_agent_scoped_management`，否则作用域请求返回 501，
  而不是悄悄改错分桶。Gateway 保留调用方的大小写拼写，因为 Mem0 把 agent 名
  当作区分大小写的存储身份；DeerMem 仍在内部自行做小写规范化。([#5565])

- **内存：** 记忆提取新增可选的 Jev（TypeSafe）预筛和信号分类，默认均关闭。
  `memory.prescreen`（`off`/`shadow`/`enforce`）在提取 LLM 调用前对每批对话分类：
  `shadow` 只记录结论、照常提取；`enforce` 允许低概率批次跳过调用并推进水位线，
  即按"本批无持久内容"消费。`memory.signal_classification`（`off`/`shadow`/
  `hints`）把 `reinforcement`/`correction` 标签合并进提取提示文本，且仅在预筛为
  `enforce` 时可以否决跳过。两者都运行在新的共享 TypeSafe 客户端
  `deerflow.typesafe` 上——它从护栏风险门提取而来（问题、阈值与策略不变），
  统一错误分类：请求级失败抛异常，问题级失败作为数据返回
  （`AnswerSet.errors_by_question`）。新增可选顶层 `typesafe:` 配置块（api
  key/env、`base_url`、model、timeout、deadline、attempts、backoff）供所有消费者
  共享——消费者自身 `config` 优先，既有护栏部署不受影响。`config_version` 从 49
  升到 50（`make config-upgrade` 合并新键），`backend/scripts/eval_memory_prescreen.py`
  提供开启 `enforce` 前必须通过的影子评估（精确的 Clopper–Pearson 错过率上界、
  分层检查），证据不足时报 `INSUFFICIENT`。([#5906])

#### 知识与检索

- **知识：** 新增可独立安装的只读 WeKnora 扩展，复用共享的目录、范围、检索和引用
  流程。显式的端点/租户与 DeerFlow 用户绑定限制访问，经验证的证据及文档/知识库
  校验保留来源归属。支持 WeKnora v0.8.3，不冒充单个上游用户。([#6950])

- **知识：** 通过扩展 API 0.2.7 的提供方注册、能力检查和不可变运行快照，让只读
  提供方目录与范围选择脱离对 RAGFlow 的依赖。已注册提供方使用稳定的
  `knowledge_search` 接口与共享来源制品。([#6904])

- **知识：** 引入与提供方无关的只读检索结果、能力和共享来源证据。LightRAG 与
  RAGFlow 可以使用统一引用，同时继续兼容完整的 RAGFlow 原生快照；来源归属在预算
  裁剪、委派和重放后仍然保留，调用者伪造的来源键会在 Gateway 边界被剥离。([#6716])

- **知识库：** 自定义智能体对话可以按消息为 RAGFlow 检索划定范围。
  通过可选开启的知识库选择器，可为单轮选择全部运维已批准的数据集、
  特定数据集/文件，或本轮不做检索；该选择会以经过校验且不可变的
  `knowledge_scope` 快照存放在 HumanMessage 上，并在 Gateway 准
  入、中间件、RAGFlow 检索以及原生与批量子智能体处统一强制执行——
  超出允许清单的选择会失败关闭（fail closed），scope id 也绝不会进
  入模型输入或追踪。默认关闭，由
  `knowledge_base.scope_selection_enabled` 控制（配置版本 41）。
  ([#5238])

- **RAGFlow：** RAGFlow 检索结果现在带有可核验的来源引用。
  点击行内知识引用、Sources 中的文档标题链接或回答的知识来源列表，
  即可打开检索到的摘录、数据集与文档名称，以及 RAGFlow
  提供时的页码，且会话重新加载后来源仍然可用。`knowledge_search`
  会把不透明的引用链接与有界的原生 tool-message 工件配对，
  后者保存交给模型的原始摘录（标注截断、抹除所配置的 API key）；
  普通 `task` 结果只转发子结果中被引用的已捕获来源；
  输出预算会在生效限额内保留完整的证据条目，
  对放不下的条目附带说明后省略。缺失的记录显示为不可用。
  这些是检索时刻的证据快照，而非实时的全文查看器；既有的
  `knowledge_search()` 直接调用方仍获得字符串返回类型。([#5551])

- **社区工具：** 图片搜索工具现在暴露 `color` 与 `license_image`
  过滤器。二者此前已接入请求路径，却在工具签名中不可达，智能体无法
  在为图像生成寻找参考图时把结果收窄到特定调色板或已获授权的图片。
  合法取值遵循 `ddgs`（`color`：从 `Monochrome` 到 `White`；
  `license_image`：`any`、`Public`、`Share`、`ShareCommercially`、
  `Modify`、`ModifyCommercially`）；不设置过滤器时发出的请求与之前
  完全一致。([#5723])

- **搜索：** Serper `web_search` 接受可选的模型参数 `time_range`
  （`day`、`week`、`month`、`year`），映射为 Serper 的 `tbs` 参数
  （`qdr:d|w|m|y`）；省略或传 `null` 保持原有的不受限请求，非法值在发起
  HTTP 请求前即被拒绝，Serper `image_search` 不受影响。([#6113])

- **抓取：** Jina `web_fetch` 支持通过其 `tools` 配置项开启有界重试：
  `max_retries`（默认 `0`，关闭）与 `retry_budget_seconds`（默认 `30`）。
  仅 HTTP 502/503/504 与连接建立失败会重试；退避等待在覆盖所有尝试的共享
  预算内随机化，开启重试最多发出 `1 + max_retries` 个上游请求并增加开销。
  ([#6143])

#### 技能

- **技能：** 回答会展示其加载了哪些技能，并提供可检视的快照。成功读取受配置管理的
  `SKILL.md` 与显式斜杠激活现在会记录有界的只读快照，回答工具栏新增 Skills 菜单，仅列出
  该回答所属运行加载过的技能；选中一项即打开被捕获的文件（含 frontmatter 的原始
  Markdown，包内相对链接保持为不可导航的引用），桌面端为可调整大小的面板，移动端为底部
  抽屉，复制会返回原始 Markdown。运行日志在最终答案上持久化首次加载顺序的聚合记录，使
  分页历史同样保留证据；没有加载证据时该入口隐藏。([#5758])

#### 模型与集成

- **决策：** 为现有工具风险门禁、记忆预筛选和信号分类槽位新增可选启用的 OpenAI
  Decisions 后端。通过现有 `use:` 路径配置适配器并显式指定模型，保留当前阈值、失败
  策略、审计和有界传输行为。([#7127])

- **向导：** 新增可选的 API Route 网关预设，使用 `https://global.api-route.com/v1`、
  `API_ROUTE_API_KEY` 与现有 ChatOpenAI 集成，默认模型为 `gpt-6.1-sol`。([#6579])

- **模型：** 管理员可以通过提供方预设、模型 ID 和 API key 注册受管模型，并可选自定义
  端点与高级能力。保留凭据加密、配置文件定义的名称及乐观修订检查，变更后刷新对话与
  智能体的模型选择器。([#6757])

- **serper：** 支持用 `SERPER_BASE_URL` 配置兼容的网页与图片搜索端点，在配置的
  基础地址后追加原有路由，保持 `SERPER_API_KEY`、请求载荷和结果解析不变。未设置
  或设置为空时仍使用现有端点。([#6483])

- **社区工具：** 新增 Unbrowse `web_fetch` provider——以 Markdown 形式返回页面
  内容：普通 HTTP 足够时直接抓取，需要 JavaScript 的页面则在 Unbrowse 托管的
  云端浏览器中渲染（`render: auto|never|always`）。每次抓取仅一次 JSON-RPC
  POST，不引入新依赖。([#5981])

- **模型：** 管理员现在可以从“设置 → 模型”管理共享模型，
  无需编辑服务器配置。新的仅管理员端点
  `GET/PUT /api/managed-models` 与
  `POST /api/managed-models/test` 维护
  `$DEER_FLOW_HOME/managed-models/` 下的加密目录——凭据永不返回，
  省略的键保留已保存的值，过期的编辑会按 revision 被拒绝。
  已启用的托管配置会追加到新的生效配置快照中；YAML
  配置保持只读并在命名冲突时胜出。首个版本支持 OpenAI 兼容的 Chat
  Completions 端点；既有的模型鉴权仍然适用。([#5596])

- **模型：** 为模型档案新增声明式推理能力契约。模型可在旧布尔值之外声明可选的 `reasoning:`
  块（`thinking: unsupported|optional|required`、`on_disable_request`、`dialect`、
  `history` 与 `effort: {values, default, aliases, path}`），相互矛盾的档案在配置加载时
  直接失败。`create_chat_model` 在所有位置强制同一份规范化策略——主智能体、子智能体、
  摘要与标题生成——必需思考的模型不会进入关闭分支，effort 取值经别名映射或回落到声明的
  默认值，而不是原样发送。`GET /api/models` 与 `DeerFlowClient` 新增 `reasoning` 对象
  （`source: legacy|contract`），前端按模型声明的取值生成 effort 菜单（例如
  GLM-5.3-Flash 的 `Low/High/Max`），并对必需思考的模型隐藏"关闭"；`PATCH
  /api/v1/auth/preferences` 接受特定提供商的 effort 词。没有该块的档案保持旧路径不变。
  ([#5780])

- **社区工具：** InfoQuest 工具不再阻塞 agent 事件循环。`InfoQuestClient` 的
  `fetch`/`web_search_raw_results`/`image_search_raw_results` 此前用阻塞的
  `requests.post(..., timeout=30)`，启用该社区工具时每次调用最多让事件循环停顿
  30 秒。现在改用 `httpx.AsyncClient`，`web_search`/`web_fetch`/`image_search`
  工具包装改为协程，`web_fetch` 还通过 `asyncio.to_thread` 把 CPU 密集的可读性
  正文抽取放入线程——与此前迁移的 `jina_ai` 一致。返回值、错误文案和 30 秒
  传输超时均不变。([#5782])

- **社区工具：** Tavily 的 `web_search`/`web_fetch` 工具不再阻塞事件循环：
  `_get_tavily_client()` 现在返回 `AsyncTavilyClient`，`web_search_tool`/
  `web_fetch_tool` 改为协程并 await `client.search(...)`/`client.extract(...)`，
  无论成功失败都会关闭客户端。凭证处理不变——工具配置没有 key 时仍以
  `api_key=None` 构造客户端，由 SDK 继续从环境变量读取 `TAVILY_API_KEY`。
  ([#5784])

- **社区工具：** Firecrawl 的 `web_search`/`web_fetch` 工具改为协程工具：
  `_get_firecrawl_client()` 返回 `AsyncFirecrawlApp`，工具改为 await
  `search()`/`scrape()`，不再走此前会阻塞事件循环的同步调用。结果归一化、
  错误处理、API key 处理和自定义 `api_url` 行为均不变。([#5786])

- **社区工具：** 图片搜索工具不再在事件循环上执行 DuckDuckGo 搜索。
  `image_search_tool` 现在是协程，通过 `asyncio.to_thread` 把配置解析和阻塞的
  `DDGS` 调用一并交给工作线程（`ddgs` SDK 没有异步 API），在读取配置文件和网络
  请求期间保持事件循环可响应。搜索参数、结果结构、超时和错误处理均不变；已
  发出的请求无法取消，工作线程最多存活到既有的 30 秒超时。([#5788])

#### 渠道

- **渠道：** 将显式的主动群通知目标推广到飞书、QQ 和企业微信，并为普通 Web/后台
  运行的完成、终态失败和等待用户输入新增可选 IM 通知。复用属主偏好、绑定和通知
  发件箱；运行时事件开关默认关闭，目标完成通知要求裁定为已达成，已回答的澄清会在
  发送前被丢弃。微信个人通知仍仅面向个人。([#6903])

- **渠道：** 为已连接的飞书、企业微信、微信和 QQ 新增共享通知偏好，并支持微信/QQ
  主动私信投递。静音会原子取消待发送/重试中的发件箱记录，重新启用不会释放旧积压。
  微信要求有效的属主/机器人会话上下文；QQ 投递要求平台返回非空消息 ID 确认。([#6850])

- **飞书：** 定时任务可以显式选择一个额外的已绑定群，通过现有发件箱接收通知。
  省略目标字段时保留原选择，`null` 清除选择；发送时会检查属主和绑定，不会回退到
  另一个群。([#6762])

- **飞书：** 以 Markdown 卡片向已绑定用户投递定时结果与生命周期通知。目标来自
  经验证的私聊绑定，不会把群或旧版聊天 ID 猜测为私人收件地址。([#6753])

- **channels:** IM 通道可以在多个 Gateway 实例上运行。`channels.leader_lease`
  生效时（默认 `auto` 跟随多进程信号），每个 provider 的平台连接只属于在新表
  `channel_leases`（迁移 `0042_channel_leases`）中持有该行的那个实例：归属由一条
  upsert 依据数据库时钟判定，续约携带防护 epoch，持有者按自己的单调时钟在对端
  可以连接之前先停传输，因此数据库卡住也不会出现两个 Telegram 轮询者或两个
  Discord 会话。持有者崩溃后，对端在 `lease_seconds + grace_seconds` 再加一个续约
  周期内接管；正常停止的持有者会释放租约，对端在下一次心跳接手；停止超时的传输保留
  租约直到过期。GitHub webhook、消息总线和 manager 仍在每个实例上运行。
  `GET /api/channels/` 会报告每个 provider 的 `leader`，`running` 在每个实例上都反映
  持有者的传输状态，所以无论负载均衡把请求发到哪个实例，Web UI 的 provider 列表和
  连接流程都能正常工作；定时任务的 IM 通知只由该 provider 的持有者认领。启动门禁在
  拒绝 `enabled: false` 时改为推荐 `auto`/`true`，并拒绝没有 SQL 数据库的显式
  `enabled: true`。从 Web UI 保存的凭据仍要等持有者下次启动该通道才生效，故障切换会
  取消进行中的 IM 回复。 ([#6843])

- **channels:** 新增 `channels.leader_lease` 配置段（`enabled: auto|true|false`、
  `lease_seconds`、`grace_seconds`；仅启动时读取），为按 provider 的 leader 租约预留，
  落地后每个 IM 平台连接只由一个 Gateway 实例持有（传输归属本身另行提交，在此之前
  启用通道时仍需保持单实例）。多进程启动门禁现在会在
  `channels.*` 启用了 GitHub 以外的 IM 通道、或 `channel_connections` 允许从
  网页连接时拒绝 `enabled: false`，错误信息列出相关 provider 和当前真正可用的补救方式；格式
  错误的配置段在任何拓扑下都会拒绝启动。`auto` 跟随多进程信号，单实例行为不变。
  `ChannelService` 不再把该配置段当作 provider，双 Gateway 联调脚本也不再改动它。
  `config_version` 升至 60；Helm chart 与文档保留"启用通道时保持 1 副本"的提示，但不再只靠
  这条注释：门禁现在会对显式关闭租约的情况强制拒绝。 ([#6746])

- **渠道：** 现在可以在 Web UI 中扫码连接微信。
  侧边栏与设置中的连接对话框新增二维码登录，带进度、配对码输入、
  过期与重试状态，以及一个保留未过期绑定指令的“再次扫描”选项；
  凭据保存在后端，且只有微信渠道会重启。
  新的微信连接默认走扫码登录，手动输入 token 仍然可用。([#5582])

- **scheduler:** 把定时任务的运行结果推送到任务所有者已绑定的 IM 身份：
  完成钩子把结果写入持久化的 `notification_deliveries` outbox，
  由 `NotificationDeliveryWorker` 负责投递。仅当 `channel_connections.enabled`
  为 true 且渠道服务在运行时生效；手动触发和中断不推送，等待投递期间被解绑的
  身份也不再推送。目前只有企业微信实现了主动推送 `send_notification`，
  其它渠道在实现之前会在 outbox 中显式失败。
  (issue #4254, [#4843], [#6135])

- **频道：** 新增 QQ 频道，通过腾讯 QQ 开放平台官方 WebSocket 网关接入，
  无需公网回调地址。支持文本单聊（C2C）与群 @ 消息的文本回复，并遵守 QQ
  被动回复配额（同一来源单聊 60 分钟 4 条、群聊 5 分钟 5 条），支持
  `allowed_users`、`channel_connections` 一次性 `/connect <code>` 绑定及
  按发送者隔离的群话题。([#6081])

#### 认证与防护

- **鉴权：** 让 `skills` 策略键同样约束面向用户的技能列表入口的可
  见性。此前策略拒绝 skills 的角色仍能在斜杠命令自动补全、
  `GET /api/skills`、`GET /api/skills/custom` 与
  `GET /api/skills/{name}` 中看到所有技能，要到激活时才发现被拒
  绝。列表可见性现在经由
  `filter_resources(principal, "skill", ...)` 处理，与
  `list_models` 一致：被拒绝的名字从列表中消失，详情端点返回与真实
  缺失逐字节相同的 404（不构成存在性 oracle），匿名调用方保持不过
  滤，provider 解析错误遵循 `authorization.fail_closed`。管理端点
  仍由 `require_admin_user` 把关；运行时激活授权仍沿用 #4541 的
  层。([#5489])

- **中间件：** 为绑定模型的上下文新增确定性、可选开启的 PII 脱敏
  （`pii_redaction.enabled`，默认关闭）。`PiiRedactionMiddleware`
  会把真实用户消息与远程内容工具结果中的 PII（与工具结果清洗器同一
  白名单）改写为 `[EMAIL_1]` 之类的不可逆占位符，仅用正则检测
  器——邮箱；OpenAI/AWS/GitHub/Slack/Google API 密钥；经 Luhn 校
  验的信用卡；国际/中国/美国电话号码；中国身份证号、CPF、CUIT/RFC
  国民身份证号。不存储任何映射。占位符编号跨回合稳定（每次模型调用
  都按值去重的计数器重新脱敏整段对话），外化的工具输出副本同样持有
  脱敏后的文本，子智能体自动继承该中间件。原始文本仍留在线程状态
  中；默认行为不变。([#5527])

- **前端：** 输入框（composer）发送改为受 `runs:create` 权限把关。
  两条聊天路由都会解析 `canCreateRuns`，共享 composer 在
  `submitThreadMessage` 顶部检查它——这是提交按钮、回车发送、目标
  设置触发的 run 以及程序化提交的唯一汇聚点。被拒绝的角色会得到一
  个禁用的发送按钮，通过 `aria-label`/`title` 自我解释，提交时弹出
  info toast，草稿文本保留以便重试；流式传输期间按钮仍如常作为
  `runs:cancel` 的停止控件。缺失或为 null 的权限列表对混合部署保持
  宽容。与 #5294 的停止把关相对应。([#5528])

- **护栏：** 新增可选的 TypeSafe (Jev) 工具调用风险闸门
  `deerflow.guardrails.typesafe:TypeSafeGuardrailProvider`，通过
  `guardrails.provider.use` 选择。每个被探测的调用会向 TypeSafe
  System One 发送一个携带工具名与完整参数 JSON 的是非题，并在达到
  `threshold`（默认 0.5）时以模型可据此调整的 `ToolMessage` 错误拒
  绝。`allowed_tools` 仍是在发出任何请求之前于本地强制执行的硬性许
  可列表；过大或无法序列化的参数在本地拒绝，零网络请求；provider
  错误遵循 `guardrails.fail_closed`。这是唯一会把工具参数发给第三
  方的护栏 provider——启用前请先评估出站流量。`config_version`
  由 46 变为 47。([#5712])

- **鉴权：** 插件动作与管理操作现在经由所配置的鉴权 provider
  把关。`POST /api/plugins/{ns}/actions/{name}` 现在要求对
  `<ns>/<action>` 作出 `plugin_action`/`invoke` 决策，检查在解析
  之后、读取请求体之前进行，拒绝时返回 `403`；
  `deerflow-extension-api` 新增的
  `require_plugin_management`/`arequire_plugin_management`
  为扩展贡献的管理路由提供 fail-closed 检查，带有独立的
  `read`/`write` scope；内置 RBAC 新增 `plugin_actions` 与
  `plugin_management` 键，省略键即表示该资源不受限制；插件
  工具描述符现在报告 `source: "plugin:<namespace>"`。在设置
  `authorization.enabled: true` 之前强制执行保持关闭；
  extension-api 契约版本 0.2.4、`config_version` 49。([#5842])

#### 扩展与插件

- **工作流：** 为兼容的单 Gateway 工作流新增显式、经认证的重启恢复。持久化的桥接
  日志重放已确认的请求与结果，重新检查会话权限及兼容性；无法确定子运行是否已接纳时
  要求对账，不会静默再次派发。恢复不会批准尚待人工审核的输出。([#7075])

- **技能：** 为可信学习扩展新增带保护的演化宿主 API，包括扩展 API 0.2.7 中有界的
  已完成运行证据与绑定扩展来源的技能变更能力。经运维显式授权，可以对现有已启用
  自定义技能的正文/描述进行不可变暂存、校验、比较并交换发布、回退和崩溃恢复。
  自动发布仅支持 POSIX 单主机本地存储；不包含学习插件或审核 UI。([#5645])

- **工作流：** 新增不可变的具名定义、持久化属主审批、进程内人工检查点与带版本的
  制品字节快照。预览、审批和下游读取使用同一份已审核字节；绑定运行的配置证据记录
  实际智能体装配结果，不暴露凭据或原始提示词。([#6920])

- **工作流：** 新增默认禁用的 Script workflows 扩展，支持串行、分支与有界并行的
  智能体运行。能力受限的 QuickJS 子进程无法访问环境凭据、文件系统或网络；按属主
  隔离的记录及启动/查看/取消工具支撑本地化工作流页面，并对不确定的接纳结果要求
  显式对账。([#6858])

- **扩展：** ModelTool 插件可以通过 `PluginToolResult` 选择启用
  `response_format="content_and_artifact"`，将结构化证据与模型可见文本分开保留。
  content/artifact 在统一的 64 KiB UTF-8 JSON 上限内校验并生成快照，同时保留默认
  JSON 返回兼容性与宿主绑定身份。([#6861])

- **扩展：** 为 Agent Teams 新增历史分页、已完成结果搜索与有界结果读取，消息轮转或
  服务重启后仍然可用。按属主限定且绑定查询的游标与截断来源信息，让检索无需再接纳
  一次智能体运行。([#6793])

- **插件：** 全栈插件 API 与一个书签示例包。部署安装的
  Python 扩展现在可以自带浏览器页面、会话动作与模型工具：
  `registry.plugin(PluginContribution(...))`（extension-api 0.2.2）
  在同一个插件命名空间中注册贡献，带鉴权的描述符、ES
  模块与声明的动作在 `/api/plugins` 下提供服务，
  前端在运行时加载插件页面、工作区页面与会话动作。
  `deerflow-extension-bookmarks` 示例端到端地演练了
  这条路径；默认不启用任何插件。([#5647])

- **插件：** 全栈插件现在支持 manifest 与静态资源目录。
  extension-api 0.2.3 新增
  `BrowserAssets(module, root, manifest="ui_manifest.json")`，
  作为 `BrowserModule` 的姊妹 API：带版本的 manifest
  指定入口模块，并列出从 namespace/content-revision URL
  服务的文件，附带认证、正确的 MIME 类型、`nosniff`、document
  sandbox 策略与不可变缓存。打包入口以原生带凭证的模块图加载，
  插件因此可以拆分 JavaScript 并用相对导入解析 CSS/图片；
  既有内联模块继续可用。([#5685])

- **扩展：** 扩展路由现在可以请求绑定到已认证请求用户的 run 证据读
  取器。新增的 `resolve_run_evidence_reader(request)` 与
  `require_run_evidence_reader(request)` API 返回不可变的按用户隔
  离 `RunEvidenceReader`，受 `runs:read` 限制，并保留不可见 run 的
  行为与作用域边界上的游标校验。既有全局读取器仍对受信任的 Gateway
  生命周期服务开放。`deerflow-extension-api` 升级到 0.2.2。
  ([#5727])

- **插件：** 新增独立示例插件 `deerflow-extension-jev-context`
  （`community.jev-context`），从长对话中修剪过期的工具结果。它通
  过 lead agent 的 `before_model`/`abefore_model` 钩子向 Jev 询问
  旧的只读工具结果，并缩短保留概率较低的内容，同时保护近期消息、工
  具调用记录、host 标记的错误、技能读取与多模态内容。需要部署方显
  式启用，且 Jev key 只能来自环境变量；请求失败时保留原始历史。修
  剪是有损的并会持久化到图状态——禁用插件不会恢复被删减的文本。
  ([#5731])

- **插件：** 新增独立示例插件 `deerflow-extension-jev-classify`
  （`community.jev-classify`），贡献 `classify_texts` 模型工具：针
  对调用方提供的 2-32 个类别给 `{id, text}` 条目打标签，并按输入顺
  序返回每个条目的一个标签与状态。提供两种由部署选择的后端：Jev
  （每个条目一道选择题）或 OpenAI 兼容的 chat endpoint（要求返回经
  过校验的 JSON 标签列表）。调用按批进行（默认每请求 10 条），并发
  有上限，截止时间 25s；失败按条目显式报告，不做任何重试。
  ([#5735])

- **扩展：** 打包扩展现在可以在运维者授予的限额内调用宿主模型。
  `plugins[].host_access.model_invocation` 把逻辑角色映射到模型，
  共享按安装计的并发、有界准入、超时与输入/输出限制；extension API
  0.2.4 新增请求/结果契约与 `ExtensionRuntimeDeps.model_invoker`。
  调用使用宿主的模型工厂与追踪，并在子进程中做内联 Draft 2020-12
  schema 校验；未获授权的扩展仍得到 `None`，授权遵循需要重启的
  plugin 生命周期。([#5796])

- **示例：** 新增 `deerflow-extension-jev-screening`，
  一个可选启用的打包扩展，会把抓取内容中被注入的指令以建议
  （advisory）形式标记出来。`TOOL_VISIBLE` 中间件对可见的
  `web_fetch`/`web_search`/`image_search`/`web_capture` 与 MCP
  工具结果中的每条文本消息，基于脱敏后的摘录单独发起一次模型
  请求进行分类（每次调用至多八条消息），`before_model` 随后把
  最近一步工具的被标记消息替换为固定的建议前缀，绝不改动原始
  内容。经 `plugins:` 加载；在设置 `config.enabled` 之前保持
  惰性，provider 失败与超时会原样放行结果，没有任务存储时的
  运行不会筛检任何内容。([#5833])

- **mcp：** 管理员缓存重置（`POST /api/mcp/cache/reset`）现在会在
  `extensions_config.json` 旁写入持久的代次标记，共享该目录的每个 Gateway
  worker 都会在下一次 MCP 查询前清退各自的工具缓存与会话池——从未改动
  配置文件的远端 `tools/list` 变化也随之生效。响应以 `scope: shared_config`
  标识共享目录重置，无法解析配置路径时返回 `scope: process`；文件系统
  相互独立的副本不会被隐式覆盖。([#6126])

- **扩展：** 能力中心的扩展画廊默认展示仓库内置的扩展目录——
  **行为变化：** 未注册任何插件的部署现在会看到五个示例包，附带本地化的
  名称、描述、搜索和安装说明链接，而不是空白页面。运行时描述符按显式
  namespace 合并进同一列表，不产生重复行。仅目录条目只是发现用的元数据：
  不声称安装或启用状态，也绝不进入模块加载器，在运行时发现进行中或不可用
  时依然可见。([#6188])

- **扩展：** 全栈插件现在可以向输入框的 `@` 提及选择器提供候选。浏览器
  模块的可选 `mentionProviders` 会与内置技能、文件、对话一起参与搜索；
  选中后插入行内令牌，提交时发送可读的 `@label` 文本，并附带带命名空间的
  `additional_kwargs.extension_mentions` 元数据（最多 16 个引用）。查询
  有防抖与长度限制，绑定查看者与线程，并在查询、查看者、语言或已安装
  快照变化时立即失效；某个提供方失败或超时不会影响其他健康候选。这些
  元数据属于用户输入而非授权凭据——插件必须自行校验被引用对象与查看者
  权限。([#6189])

- **扩展：** 打包扩展现在可以获得宿主绑定的完整 Agent 运行控制
  （extension-api 0.2.5）。插件后端动作与模型工具会收到
  `context.agent_runs`，扩展贡献的路由可调用 `require_agent_runs(request)`，
  获得 `create_thread`、`start`、`resume`、`get`、`get_state`、`wait`、
  `cancel` 等操作，全部经由 Gateway 常规准入、检查点与取消机制。该句柄
  绑定到已认证用户：每次操作都会重新校验权限与属主，仅会话凭据或本机
  关闭鉴权模式可获得该能力（PAT 与内部/渠道调用方不会获得），幂等键按
  插件命名空间隔离，句柄不可序列化、也无法跨重启存活。([#6190])

- **扩展：** 新增 agent-teams 示例插件，让已有的完整自定义 Agent 以团队协作：每个
  成员保留绑定其 Agent 的持久会话，成员通过原生 `@` 提及与定向请求相互委派工作，
  同级请求异步执行，并在独立的团队页面上共享活动流。团队按用户隔离，通过
  `config.yaml` 的 `plugins:` 选择性启用；Capability Center 在安装前就会列出该
  示例并附本地化的安装说明。([#6243])

#### 持久化

- **持久化：** 新增 checkpoint 保留服务，在 #5255 契约之上实现
  #4189 第 3 项的删除侧。默认会修剪末尾的纯 duration 叶子（每个叶
  子都会物化其父节点的负载，移除即可回收父节点大小的行，且不触碰仍
  存续的链）；被取代叶子的兄弟分支修剪仍保持可选，由
  `prune_leaf_sibling_branches` 控制，因为客户端可能把它们当作恢复
  点。恢复头、其祖先链以及仍有活跃 pending-writes 行的 checkpoint
  均受保护。尚无生产触发路径——调用接线将另行落地。([#5308])

- **存储：** 新增内容寻址的 blob 存储契约（`deerflow/storage/`），
  即 #4189 第 2 项的存储抽象部分。`BlobRef`（sha256、size、kind、
  content type）与分层的 `BlobStore` 接口一起发布，并附带
  `local_fs` 默认后端：分片布局、原子发布、读取时校验摘要、并发写
  入可收敛。纯增量且需主动启用——`blob_storage.enabled` 默认为
  `false`，尚无任何生产方迁移过来（图片查看与外置工具结果是已点名
  的后续项），因此未设置的部署行为与今天完全一致。([#5361])

- **持久化：** 启用 blob 存储后，被外置到虚拟 `read_file` 路径的超大工具结果
  会同时写入共享 blob 存储，处理下一次模型调用的 Gateway 会在模型读取前在
  本地恢复经摘要校验的原始字节——此前完整内容只存在于执行工具调用的那台
  Gateway 上，负载均衡后的后续读取会遇到失效路径。blob 写入失败或超出
  64 MiB 生产者上限的结果会回退为内联内容，而不是留下不可持久化的路径；
  blob 存储默认仍为关闭。([#6159])

- **持久化：** 启用 blob 存储后，通过 `view_image` 查看的图片会连同本地路径
  一起持久化到共享 blob 存储，这样后续落在另一台 Gateway 上的模型调用可以从
  校验过的共享字节重建图片上下文，而不会因写入方本地文件缺失而丢失。存储
  写入失败会返回通用工具错误，而不是保存虚假声称跨实例持久的状态；blob
  存储默认仍为关闭。([#6160])

#### 前端

- **前端：** 将能力中心统一为带插件配置与自定义智能体选择的可搜索
  目录（catalog）。目录条目建立在既有 MCP、Lark CLI 与技能服务之
  上，携带本地化元数据、分类、图标与可编辑的配置表单；MCP 安装在保
  存前校验必需的 transport 字段，普通用户看到的是安全化的安装投
  影，管理员变更保留其角色检查。自定义智能体获得稳定的 MCP 安装 ID
  与显式的插件/技能选择——省略或为 null 的选择继承所有已启用的连
  接，空列表则一个都不选——冲突的安装 ID 会在写入时被拒绝，含义不
  明的 ID 在运行时被排除；该选择会贯穿普通与持久化的批量委派，且不
  改动共享的 MCP 缓存，也不授予任何授权。捆绑钉钉/企业微信群通知与
  HubSpot CRM 工具；既有 MCP 与 Lark 工作流保持不变，也不会自动启
  用任何东西。([#5497])

- **前端：** 输入框支持行内 `@` 引用：在光标处键入 `@` 或点击 `@` 按钮会打开
  分组选择器，可搜索已启用的技能、当前项目文档和其他会话，插入的原子引用
  可通过常规编辑删除。一条消息最多可选 16 个去重技能，每个选择在激活前都会
  经用户注册表与智能体允许列表校验。([#6063])

- **前端：** 输入框的 `/` 菜单现在只列出内置的 `/goal` 与 `/compact` 命令。
  **行为变更：** 网页端斜杠菜单不再选择技能——请改用 `@` 内联引用选择技能；
  旧的已选技能气泡被移除，旧草稿中的技能选择会恢复为内联引用，手动输入的
  旧式斜杠文本仍按普通消息提交。([#6154])

- **前端：** 输入框上方的目标栏现在说明激活的 `/goal` 在做什么、为什么停下。运行推进
  目标时显示“进行中”；自动续跑停下后显示“已停止”“等你回复”“等待中”“未能检查目标”
  或“已暂停”，第二行写明原因和下一步，不再一直显示“续跑中 8/8”或看起来像刚设置的
  目标；“详情”里有完整目标和评估器原话。目标达成后显示“目标已达成”（以及自动续跑
  了几次），直到对话继续往下走，刷新后也一样；第一次运行就达成的目标不会再残留在
  目标栏里。设置了目标时，最后一轮的编辑铅笔改为灰显并附提示，而不是直接隐藏；消息
  工具栏在键盘聚焦时也会显示。因还有运行未结束而被拒绝的 `/goal` 会保留草稿并说明
  原因。([#6556])
### 变更

- **工具输出：** 被后续操作取代的 `write_file` 载荷省略现在改为显式启用。该优化仍可
  使用，但默认会保持发送给模型的历史只追加，避免后续文件操作使 provider 的提示词缓存
  前缀失效。([#7319])

- **技能：** 将 `allowed-tools` 作为不强制执行的兼容性元数据。激活技能不再隐藏或
  阻止智能体配置与宿主授权已经允许的工具，即使该声明为空也是如此。保留解析、校验、
  导出、技能激活权限，以及现有的密钥和用户隔离边界。([#6935])
### 修复

- **项目：** `_convert_and_publish` 中的暂存丢弃改为经
  `await_drained` 排空，读取器被反复取消时，unlink 工作线程在仍持有
  single-flight 属主期间不会再被遗弃；`_remove_staging` 改经
  `cleanup_failed_atomic_write`，尽力而为的清理警告不会再顶替转换的
  结果——正常结果、原始错误或取消。遗留的暂存文件仍留给保留清扫处理，
  该清扫在既有的年龄护栏之后重试。([#7659])

- **事件：** `MemoryRunEventStore` 的记录与调用方相互隔离：写入时深拷贝
  `content` 与 `metadata`，`put`、`put_batch`、`put_if_absent`、
  `list_messages`、`list_events`、`list_messages_by_run` 返回脱离原对象的
  快照。此前调用方修改写入输入或返回的记录（包括嵌套值）会改动已存储的
  事件及之后的所有读取；`RunEventStore` 契约现在写明快照保证，
  每个后端都必须同样脱离记录。([#7423])

- **基准测试：** 在构造任何提供方之前，先拒绝负数与 NaN 的沙箱空闲超时值，并对
  BoxLite/AIO 健康检查的跳过窗口应用同样的校验。有效的零、正数与正无穷值保持既有
  行为；OpenSandbox 继续拒绝非零的跳过窗口；AIO 基准输出现在会记录被接受的值，
  且不暗示其提供方会消费这些值。空闲回收场景会在预配沙箱之前拒绝无穷大，因为它
  必须睡过所配置的超时时间。([#7651])

- **运行：** 当 `MemoryRunStore.put` 的替换快照携带不同的 `thread_id` 时，
  把该运行从前一线程的 `_runs_by_thread` 分桶中移除，桶变空时先行修剪，
  再把运行索引到新线程之下。此前该运行仍同时留在旧线程的索引里，
  按线程的查询和线程清理会在两边都看到它。移动只在该替换快照构建完成后发生，
  拷贝失败时前一行及其索引保持原样。([#7622])

- **TUI：** `/threads` 和 `/model` 选择器现在按原样显示线程标题和模型名称。此前标签
  会被当作 Textual 标记解析，标题如 `Fix [/bold] in parser` 会在打开选择器时以
  `MarkupError` 使 TUI 退出，标题中的 `[a]` 也会消失。([#7631])

- **Docker：** `docker/docker-compose.yaml` 和 `docker/docker-compose-dev.yaml`
  中的 nginx 镜像从浮动的 `nginx:alpine` 标签固定到 `nginx:1.31.2-alpine`。
  从 1.31.3 起 alpine 构建附带 musl 1.2.6，其 `pwrite()` 会发出
  `pwritev2(RWF_NOAPPEND)`；较旧 Docker 版本（以及 CentOS 7 等已 EOL 的内核）
  的默认 seccomp 配置未将其列入允许列表，于是 master 以
  `pwrite() "/run/nginx.pid" failed (1: Operation not permitted)` 死亡，
  容器陷入重启循环，`make up` / `make docker-start` 始终无法变为健康。
  1.31.2 是使用 musl 1.2.5 的最后一个 alpine 构建，其 `pwrite()` 仍用
  `pwrite64`；新增回归测试会拒绝任一 compose 文件中的浮动 nginx 标签。([#7643])

- **MCP：** 当 MCP 工具结果在 `_convert_call_tool_result` 中包含内联的
  `AudioContent` 块时，抛出指明 MIME 类型的 `NotImplementedError`。
  此前此类块落入兜底的文本转换，音频的 Python repr——包括其 base64
  载荷——会被字符串化进模型可见的工具文本；text、image、resource-link
  与 embedded-resource 块照旧转换。([#7628])

- **技能：** 触发评估器的子进程 stdout 现在读到 EOF 为止，而不是在进程退出时
  停止。`run_single_query`
  （`skills/public/skill-creator/scripts/run_eval.py`）逐行解析到达的输出，
  并在 EOF 时补一个换行，使末尾没有换行符的最后一个 JSON 事件仍能解析。
  此前子进程退出时仍缓冲的输出只被追加进缓冲区而从未解析，已完成运行的
  收尾 `result` 事件因此被丢弃，该查询被评为未触发。([#7043])

- **渠道：** 钉钉 AI 卡片不再在 Gateway 事件循环上获取 access token。此前创建卡片和流式更新卡片
  都会调用 dingtalk-stream 的同步 `get_access_token()`，它用 `requests` 发请求且没有超时，因此
  首张卡片以及之后每次 SDK token 刷新（约每两小时一次）都会在整个请求期间阻塞所有渠道、请求和
  流；钉钉无响应时会一直阻塞。现在卡片调用使用渠道自身带超时的 token，流式更新时 token 获取失败
  会回退为 Markdown 回复，而不是丢弃这次更新。([#7597])

- **网页抓取：** 缓存 Readability.js 不可用的探测结果，并在 Node 抽取器首次出现
  进程启动失败后停止重试。没有可用 Node/npm 工具链的安装环境会在后续抓取中直接使用
  现有且保留链接的 Python 回退，不再重复执行失败的子进程探测；单篇文档导致的非零退出
  仍会在后续页面重试 Node。([#5973])

- **制品：** `ArtifactFileDetail` 与 `loadArtifactContentFromToolCall` 改用
  导出的带防护辅助函数 `parseWriteFileArtifact` 解析 `write-file:` URL，
  而不是裸 `new URL` 加 `decodeURIComponent`。面板从 session storage
  恢复选择时只做字符串类型检查，因此过期或手改过的 URL（如
  `write-file:%E0%A4%A`）会在渲染时抛出 `URIError`（`write-file://[`
  则抛 `TypeError`）；被拒绝的 URL 现在退化为原始字符串，内容加载返回
  `undefined`。([#7609])

- **网页抓取：** 基于 Node 的 Readability 提取只探测一次并记住结论：
  `ReadabilityExtractor.extract_article` 在锁下查询 readabilipy 的
  `have_node`，缓存结果，并把 Node 可执行文件缺失（`FileNotFoundError`）
  视为环境级问题，设置 `_readability_js_launch_failed`，让后续提取直接走
  纯 Python 回退。此前每次抓取都要先付出失败的子进程启动与警告才回落；
  文档特定的非零退出（`CalledProcessError`）仍保持 Node 启用，因为只有
  当前文档失败。([#7617])

- **脚本：** `make dev` 和 `make start` 不再把检出目录的 `.env` 当作 shell 脚本执行。此前
  `serve.sh` 用 `source` 读取它，`$$` 会变成 shell 的 PID，反引号和 `$(...)` 会执行命令，未加引号
  且含空格的值会把第二个词当作命令运行，启动脚本以退出码 127 中止。这些值还会覆盖 Gateway
  自己读取的 `.env`，例如 `AUTH_JWT_SECRET` 中的 `$$` 会让密钥每次启动都变化。现在启动脚本按
  python-dotenv 的规则解析 `.env`，保留其优先于 shell 导出变量的行为以及 `$NAME`、
  `${NAME:-default}` 和开头 `~` 的展开，`$$`、反引号和 `$(...)` 则保持原样。([#7606])

- **渠道：** 展示文件的 IM 回复不再在事件循环上解析这些文件。此前两条回复路径（`runs.wait`
  和流式）都会对每个产物内联解析虚拟路径（`realpath`）、解析输出根目录并用 `stat` 检查文件，
  在网络存储上会让其他渠道和请求停顿。现在这些工作在工作线程中进行。([#7594])

- **渠道：** 飞书流式回复不再在每个分块上重写相同的线程绑定。此前每次向运行中卡片发送消息都会
  重新保存该回复的全部别名（每个分块约五次 `set_thread_id`：每次都是在存储锁下完整重写
  `store.json`，或一次数据库 upsert），而实际只有 `updated_at` 变化。现在非最终分块对每个
  别名每次回复只写一次，写入失败会在下一个分块重试，最终消息仍会写入全部别名。([#7593])

- **技能：** skill-creator 的 `parse_skill_md`（`scripts/utils.py`）改用
  `yaml.safe_load` 解析 SKILL.md frontmatter，与 `quick_validate.py` 和
  运行时加载器的语义一致，取代手写的逐行解析器——它此前会弄坏转义
  引号、注释和块标量。无效 YAML、非映射的 frontmatter 或非字符串的
  `name`/`description` 会抛出 `ValueError`；`run_eval.py`、`run_loop.py`
  和 `improve_description.py` 将其转为 stderr 上的 `Error:` 并以退出
  状态 1 结束。([#7049])

- **制品：** 产物 GET 找不到本地文件时，改为从共享 blob 存储提供已查看的
  图片：收到 404 时，`_get_viewed_image_blob_response` 读取线程检查点的
  `viewed_images` 元数据，按虚拟路径、`MAX_VIEWED_IMAGE_BLOB_BYTES`
  （20 MiB）、路径推断出的 MIME 类型，以及绑定到所记录 sha256、大小和
  content type 的 `viewed-image` `BlobRef` 校验该条目，然后对其要提供的
  字节重新校验摘要。在负载均衡之后，读取方 Gateway 此前没有另一实例
  查看过的图片的本地副本，请求因此 404；元数据或读取一旦失败，
  仍保持原有 404。([#6329])

- **持久化：** `FileAgentStore._stage_temp` 与
  `FileManagedSubagentStore._atomic_write` 现在在写入内容之前就把暂存的
  临时文件登记进清理。此前路径要等暂存返回后才到达调用方的清理，
  `write` 或 `fsync` 失败（例如磁盘写满）会越过暂存步骤抛出，泄漏
  `.tmp` 文件，既无清理尝试也无日志；同样的失败现在经既有的
  `cleanup_failed_atomic_write` 路径丢弃临时文件。([#7504])

- **智能体：** 输入净化仍保留用户 XML 的可还原性：`frame_untrusted_text`
  现在先转义原有的 & 符号，再转义被阻断的标签，并前置
  `_USER_INPUT_ENCODING_NOTE`，告诉模型在文件、代码、引文或工具调用
  参数中复现用户原始文本时，HTML 实体只解码一次（issue #7526）；此前
  单向转义让模型写出的所有内容里都留着 `&lt;system&gt;` 式字节。
  请求局部的 `_FramedUserText` 标记是文本由本模块加框的唯一凭据——
  出现在用户文本内部的同名标记属于数据，会被重新编码，而不是跳过该
  变换——主智能体提示词现在写明：解码只还原数据字节，不让解码出的标签
  获得指令权威。([#7556])

- **运行时：** 循环检测警告现在会让 agent 在作答前，先交付已经写入
  `/mnt/user-data/outputs` 的文件，被警告的运行不会再因为做好的文件没交付而判为失败。
  运行达到 `recursion_limit` 时，现在以 `stop_reason: recursion_capped` 结束，并给出
  一条说明，列出已生成但未交付的文件，而不是 LangGraph 的原始报错。进行中的目标会直接
  停止续跑（不调用评估模型）并保持活跃；`/wait` 把这个错误命名为
  `GraphRecursionError`；IM 渠道也会回复这条说明，而不是笼统的错误提示。([#7588])

- **安全：** 识别 Responses 原生的内容过滤终止并清除其工具调用：新增的
  `OpenAIResponsesContentFilterDetector` 加入 `default_detectors()`，
  把 `status: "incomplete"` 且 `incomplete_details.reason == "content_filter"`
  （位于 `response_metadata` 或 `additional_kwargs`）映射为安全终止，
  与令牌耗尽相区分；`SafetyFinishReasonMiddleware` 抑制时现在会把
  `invalid_tool_calls` 与 `tool_calls` 一并计入，并从克隆的消息中清除
  无效条目。此前在 `function_call` 中途被截断的 Responses 回复
  （例如参数不完整）会表现为中间件忽略的无效工具调用，重放时重新发送
  该悬空调用，提供方于是拒绝该线程。([#6965])

- **tool-output：** `tool_output.elide_superseded_writes` 默认改为 `false`，
  `write_file` 内容省略变为显式启用。省略只在同一路径的后续读取或写入
  取代该写入后才会生效，因此会改写模型请求中较早的一段，使不变历史
  建立起的 provider 提示词缓存前缀失效（#7319）；除非运维显式启用，
  否则上下文节省不再以该代价换取。无论开关如何，已存储的历史、回执与
  运行日志都保留原始参数。([#7455])

- **API：** 百分号解码失败时回退到原始的 CSRF cookie 值，而不是让
  `decodeURIComponent` 在 `fetch` 与 `getCsrfHeaders` 中抛出。cookie 在
  同一主机上的所有应用之间共享，因此另一个本地应用或代理写入的杂散、
  被截断的 `%` 转义，或过期残留值，会在网关应答 403 之前就把每个
  改变状态的请求变成客户端 `URIError`。([#7589])

- **渠道：** 连接 Slack、Discord、飞书、钉钉、企业微信、Buzz 或 QQ 时，现在会打开
  一个对话框，持续显示 `/connect` 命令，并提供复制按钮、过期时间和绑定状态，不再只是
  一闪而过的提示。机器人对 `/connect` 和 `/goal` 的回复会跟随用户在网页端选择的语言
  （否则使用 `channel_connections.notification_locale`）；IM 中的 `/goal` 也会像网页端
  目标栏一样，说明目标是否在进行、为什么停止或已经达成。([#7591])

- **技能：** 临时文件清理失败不再替换已裁定的技能发布结果。已校验的目录描述符
  提交后，`replace_main` 会删除其 `.host-mutation-*` 临时文件；此前该清理只容忍
  `FileNotFoundError`，任何其他 `OSError` 都会向上传播，掩盖发布结果，或把已裁定
  的结果变成清理失败。现在 unlink 失败会记录警告，遗留的临时文件之后仍会被
  `assert_temporary_absent` 捕获。([#7586])

- **沙箱：** 仅当虚拟根与宿主根位于路径开头时才进行转换，更长路径或 URL 内部的
  匹配不再发生。此前转换只检查右侧段边界，嵌入 artifact URL 的 `/mnt/user-data`
  会被拼接进线程的宿主目录，挂在 `/data` 的挂载点会把模型可见输出中的
  `/var/data/app.log` 改写为 `/var/mnt/data/app.log`。现在，与扫描器一同从
  `_PATH_START_BLOCKERS` 派生的共享 `PATH_START_BOUNDARY` 后顾断言，会在 bash
  命令改写、`LocalSandbox` 命令/内容解析以及两条反向掩码路径中，拒绝前面紧邻
  单词字符、`.`、`~` 或 `-` 的根；`/` 仍被允许，因此
  `file:///mnt/user-data` 的映射保持不变。([#7582])

- **检查点：** 在重放缓存的检查点历史的待处理写入之前，先校验这段历史。
  `valid_history_entry` 现在要求每条写入都是 `(str, str, ...)` 三元组，并且在
  `CachedHistorySaver` 读取时属于所请求的通道；此前的形状检查止步于列表类型的
  `writes` 字段，于是一条存成三个字符字符串的待处理写入会在物化 delta 时解包，
  无声地虚构出一个通道值。未通过校验的条目在读取时按未命中处理、写入时被跳过，
  权威 saver 因此会重建历史；缓存诊断改经带防护的 `_warn`，日志失败无法再改变
  回退行为。([#7548])

- **Docker：** 在 sidecar 镜像中打包 Lark CLI broker 仅依赖标准库的辅助模块。
  此前镜像只复制 `lark_broker.py`，但该模块从 `deerflow.utils.atomic_write` 导入
  `cleanup_failed_atomic_write`，未安装 harness 时独立 broker 会在导入时失败；
  Dockerfile 现在还会把 `atomic_write.py` 和 `file_revision_metadata.py` 复制到
  /opt/broker/deerflow/utils/。([#7542])

- **流式传输：** 用单个 Lua 脚本让 Redis 流的 END 发布变为幂等。
  属主与恢复重试现在会确认已存在的 END 标记而不是追加第二个；END 成为流尾部后
  事件无法再追加；对已清理的流执行无属主的恢复 END，是成功的空操作而不是报错。
  普通事件只检查尾部（带 `COUNT 1` 的 `XREVRANGE`）以保持 O(1)；新增
  `stream_bridge.legacy_end_scan_enabled`
  （默认 `true`，需重启）：尾部不是 END 时会额外扫描整个保留窗口，覆盖旧写入方
  写入的缓冲（其中 END 可能先于迟到的数据），应只在旧写入方停止且遗留缓冲排空
  之后才设为 `false`。([#7572])

- **社区工具：** 异步社区工具（Jina、Crawl4AI、Browserless、Tavily、SearXNG、Firecrawl、
  InfoQuest、RAGFlow、LightRAG、Jsonify 和浏览器自动化工具）不再在事件循环上读取 `config.yaml`
  和 `extensions_config.json`。每次调用最多会把这两个文件检查三次（各做一次 `stat`
  和完整的 sha256），编辑后还会在循环上重新解析 `config.yaml`，期间其他运行、请求和
  流式输出都会停顿。现在它们与图片搜索一样，每次调用只在工作线程中读取一次配置。([#7580])

- **向导：** 安装向导的 Anthropic 默认模型现在是 `claude-sonnet-5-5`，取代已退役、
  Claude API 不再接受的 `claude-sonnet-4-20250514`。针对该模型，向导会省略它拒绝的
  扩展思考（`budget_tokens`）模板与禁用思考模板。`config.example.yaml` 与配置文档中
  的 Anthropic 示例也改用同一模型。([#7585])

- **国际化：** 防止畸形的 locale cookie 破坏 locale 引导与 `formatTimeAgo`。
  `getLocaleFromCookie` 此前不加防护地解码原始值，畸形的百分号编码会抛出
  `URIError`；并且按每个 `=` 拆分 cookie，截断含 `=` 的值。现在只在第一个 `=` 处
  拆分，解码失败时返回原始值，再由 `normalizeLocale` 映射到默认 locale。
  `formatTimeAgo` 也改为对 cookie 中的 locale 做归一化，而不是把原始值强转成
  `Locale`，因此畸形但带已知前缀的 cookie 不再跳过归一化。([#7553])

- **setup-agent：** 临时文件清理失败不再替换 `setup_agent` SOUL.md 写入的
  发布结果。`_publish_text` 在 `finally` 中用 `unlink(missing_ok=True)` 删除暂存
  临时文件，该清理抛出的 `OSError` 会向上传播并掩盖发布结果；现在清理改经
  `cleanup_failed_atomic_write`，它保留原始错误并记录遗留的临时文件。([#7564])

- **子智能体：** 调用方取消时仍会排空子智能体的最终清理尾部。沙箱租约释放与扩展
  任务停止通知此前只是普通 await，被取消的调用方会跳过剩余步骤，租约释放或任务
  停止的属主关系可能清理到一半就解除；现在尾部经由 `await_drained` 执行，在清理
  落定之前一直持有容量与执行完成的属主关系，之后才放行取消。同步超时路径也始终与
  工作线程共享一个结果容器，并在请求取消之前先发布 FAILED 结果。([#7546])

- **技能：** 为公开的 `video-generation` 技能限定 Gemini 视频操作轮询的时长。
  `_generate_video_gemini` 此前在无界的 `while True` 循环中轮询长运行操作，
  永不完成的操作会永远轮询下去；新的 `_poll_gemini_operation` 把轮询上限设为
  240 次、每次 3 秒（共 12 分钟），并把以下情况作为已诊断的失败呈现而不是挂起：
  操作报错、操作完成但没有生成样本（指明 `raiMediaFilteredReasons`）、或样本缺少
  视频 URI。([#7579])

- **鉴权：** 公开的认证路由（`/register`、`/setup-status`、`/providers`、
  `/oauth/{provider}` 和 `/callback/{provider}`）不再在事件循环上读取 `config.yaml` 和
  `extensions_config.json`。每个请求都会检查这两个文件（各做一次 `stat` 和完整的
  sha256），编辑后还会在循环上重新解析 `config.yaml`，期间其他请求和流式输出都会
  停顿。现在这次读取与 `/login/local` 一样在工作线程中执行。([#7576])

- **技能：** 可选的重复声明在先时，密钥仍保持必填。`parse_required_secrets`
  此前会丢弃同名首个声明之后的所有声明，于是较早的 `optional: true` 条目会遮蔽
  较后的必填声明，技能无声地在缺少密钥的情况下运行；现在重复声明保留首个位置，
  且必填声明会把条目升级为必填。导出清单应用相同的合并规则，并以失败关闭的方式
  读取 `optional`（`is True`），与解析器把非布尔值视为必填的处理一致。([#7569])

- **测试：** 让后端测试与宿主环境配置及嵌套 Make 控制隔离。并行 make 下的覆盖率
  测试会剥去外层运行器的 `MAKEFLAGS`、`MAKELEVEL`、`MAKEOVERRIDES`、
  `TEST_JOBS` 与分片变量，使复制出的项目使用自身默认值；mounted-grep 测试重置
  `_get_custom_mounts` 缓存以解析 fixture 挂载；OpenViking 管理器测试改用隔离的
  CLI 配置与回环服务器，并清空环境中的 `OPENVIKING_*` 变量；Postgres 接管围栏
  测试在导入可选驱动之前即跳过。新增覆盖固定：记忆关闭时，压缩落盘钩子不会
  捕获任何内容。([#7567])

- **沙箱：** 停止 Gateway 时，AIO 和 E2B 沙箱不再在进行中的运行收尾之前被销毁。此前
  如果第一次使用沙箱时在事件循环线程上构造了提供方，提供方自己的 SIGTERM/SIGINT
  处理器会在信号到达时同步销毁所有沙箱：整个销毁期间事件循环冻结，正在执行的工具
  调用失去沙箱。现在由 Gateway 负责沙箱关闭，在运行收尾和 MCP 关闭之后再关闭提供方；
  嵌入式客户端和脚本保留信号兜底，SIGHUP 仍会清理。AIO 的 acquire 在关闭开始后会
  拒绝请求，与 E2B 一致。([#7560])

- **记忆：** 把 Mem0 上下文记录的去重移入读取策略边界内。上下文注入此前在
  `list_memories` 返回之后才去重，`id` 不可哈希（列表或对象）的远端记录会在
  策略之外抛出原始 `TypeError`；新的 `_deduplicate_context_records` 在
  `_read_or_fallback` 内部运行，把不可用的 ID 报告为值已脱敏的 `Mem0APIError`，
  交由 `failure_policy.read` 决定结果：`fail_open` 回退到空上下文，
  `fail_closed` 抛出 `MemoryReadError`；即使无效 ID 出现在较后分页，也不会产生
  部分上下文。首次出现的顺序与字符预算保持不变。([#7561])

- **前端：** SSO 登录后现在会回到发起登录的页面（例如分享的对话链接），不再总是打开
  默认工作区。此前登录相关页面会把所有已登录的请求都跳转到 `/workspace`，导致
  `/auth/callback?next=...` 中的 `next` 路径丢失；已登录时访问 `/login?next=...`
  也会同样丢失目标页面。前端和 Gateway 对 `next` 的校验现在也会拒绝控制字符：浏览器会
  删除 URL 中的制表符、LF 和 CR，因此 `?next=%2F%0A%2F%2Fevil.example` 可能把登录后的跳转
  导向其他网站。([#7467])

- **持久化：** 在所有宿主上，技能与智能体文本写入都保留 LF 字节。
  文本模式会把换行翻译成 `os.linesep`，因此在 Windows 上调用方提供的每个 LF 落盘
  时都变成 CRLF，而读取方看到的是 LF；技能历史记录的 `prev_content` 描述了任何
  API 视图都无法返回的修订。现在，十处持久化或评判调用方文本的写入器都会传入
  `newline=""`：本地与用户范围的技能写入器、技能历史 JSONL 与技能状态 JSON、
  `FileAgentStore` SOUL.md/config.yaml 暂存、受管子智能体存储、setup_agent 的
  SOUL.md 发布、USER.md 路由，以及 frontmatter 校验器和静态扫描器评判所用的
  临时副本。([#7501])

- **鉴权：** 已认证的 Gateway 请求不再在事件循环上读取 `config.yaml` 和
  `extensions_config.json`。解析路由权限时，每个请求都会检查这两个文件（各做一次
  `stat` 和完整的 sha256），编辑后还会在循环上重新解析 `config.yaml`，期间其他请求和
  流式输出都会停顿。现在这次读取与插件鉴权路径一样在工作线程中执行。([#7557])

- **子智能体：** 向子智能体生命周期观察者报告进行中的取消。
  `asyncio.CancelledError` 此前会绕过异步执行的终态分支，任务停止钩子在任何状态
  发布之前就运行，观察者看不到中止；现在执行器会在流清理之后发布 `CANCELLED`（对
  任务生命周期钩子呈现为 `aborted`），并附带收集器的最终用量与工具回执，然后再
  向上传播。同步超时仍报告 FAILED：`execute()` 与工作线程共享结果容器，并在
  请求取消之前先发布失败，`execute_async()` 发布 `TIMED_OUT`，且首次终态写入
  生效，因此迟到的取消无法覆盖超时结果。([#7483])

- **客户端：** 转换产物无法删除时，已裁定的上传结果保持不变。`upload_files`
  把可转换的源文件暂存在 `deerflow-upload-source-` 临时目录中，并逐个删除；
  在 Windows 上，此刻仍被打开的产物会让直接 `unlink` 抛出 `PermissionError`，
  把不安全目标的跳过或已成功的上传变成整个批次的失败。现在，逐文件的删除与
  `finally` 目录清理都改经 `cleanup_failed_atomic_write` 与
  `ignore_cleanup_errors=True`，后续文件仍会上传，报告的 `skipped_files` 与
  `files` 列表保持原样。([#7517])

- **utils：** 一次性聊天模型的构建移出事件循环。`run_oneshot_llm_detailed`
  此前内联调用 `create_chat_model`，provider 构造（可能读取本地凭据文件）
  因此发生在事件循环上；现在改为先在专用组装池上通过
  `run_assembly` 解析模型，再等待推理，并保留请求上下文。utils 指引记录了
  input-polish、follow-up-suggestion 与 project-file-summary
  调用方的卸载契约，独立的 skill-moderation 与 goal-evaluator 构造器
  则在其外，作为单独站点；覆盖测试为
  `tests/blocking_io/test_oneshot_llm_offloop.py`。([#7484])

- **渠道：** 附件投递失败会在同一会话内告知用户。`Channel._on_outbound`
  此前只记录被跳过或失败的 `send_file` 尝试，不告知用户。现在失败的文件名
  会收到一条按语言环境生成的回复（由 `attachment_delivery_text` 构建，含
  成功/失败计数，不含主机路径或提供方错误），作为普通后续消息发送；仍在基础
  `send_file` 实现上的渠道现在会声明不支持附件，并指向 DeerFlow 对话，
  而不是静默丢弃。企业微信在原始 WebSocket 帧上回复，并把通知裁剪到
  `_WECOM_MAX_CONTENT_BYTES`，回复上下文已过期时跳过该反馈，
  而不是回退到主动 API。([#7532])

- **技能：** GitHub issue 研究现在会排除 pull request。`github-deep-research`
  技能的 `get_issues` 此前返回 GitHub issues 端点的原始响应，其中包含
  pull request，因此 PR 会出现在 issue 研究结果中；现在会过滤掉带有
  `pull_request` 键的条目，客户端会继续翻页直到填满请求的条数，单页请求
  上限为 100，非正数的 limit 返回空结果。SKILL.md 现在声明 `issues` 只返回
  仓库 issue，并将 pull request 研究指向 `prs`。([#7516])

- **记忆：** 自动上下文压缩在把即将被总结的消息保存到记忆时，不再阻塞事件循环。
  使用 mem0、Honcho 或 OpenViking 后端时，这次保存是同步 HTTP 请求，Gateway 在记忆
  服务器响应之前无法处理其他请求和流式输出。现在它与每轮结束后的记忆写入一样在工作
  线程中执行。([#7530])

- **渠道：** IM 渠道的运行现在与 Gateway API 运行一样使用顶层 `recursion_limit`，不再固定
  发送 `100`；此前多步任务可能在几轮工具调用后就中止，用户收不到回答。IM 渠道
  `session.config` 中的 `recursion_limit` 仍然优先；早先的 README 示例把它设为 `100`，
  如需跟随顶层设置，请从 `config.yaml` 删除这一行。GitHub 渠道的运行不变。([#7521])

- **网关：** 生产者租约启动失败时仍接纳跨进程运行。`start_run`
  此前把 `start_producer_lease` 在跨进程桥接上返回 False 视为致命错误并抛出，
  只要后端（Redis）出现短暂抖动，一次本应健康的运行就会拿到 500，尽管桥接
  会回滚不完整的租约注册、不留下任何被追踪的状态。现在准入会记录一条警告并继续：
  未被追踪的生产者回退到历史上保守的恢复路径——等待真实的 END 或保留流的
  TTL，而不是合成的 END；worker 则独立重试自己的租约。([#7136])

- **项目：** 清空回收站时删除只读文档。在 Windows 上只读属性会让
  `Path.unlink` 以 `PermissionError`（`WinError 5`）失败，而 POSIX
  只要求父目录可写，因此一次恢复的归档或一次保留权限模式的同步
  会让已彻底删除的文档无法清除：彻底删除重新抛出异常，对应的行删除回滚，
  回收站中的文档在每次重试时都报同样的错误。彻底删除的
  `_unlink_document_file` 现在会清除该属性（以 `S_IWRITE` 调用 `chmod`，
  跳过符号链接）并重试一次 unlink，与 `config/paths.py::_clear_read_only_tree`
  一致；`FileNotFoundError` 仍视为已删除，其他任何错误照常传播，
  因此该行保持可重试。([#7499])

- **前端：** 表格单元格与记忆事实的预览按码点计数。`artifact-table-preview`
  以 120 个 UTF-16 码元（`value.slice(0, 120)`）截断单元格，并用 `value.length`
  决定是否显示展开控件；`memory-settings-page` 上的 `truncateFactPreview` 以
  140 个码元测量并截断事实预览，因此跨两个码元的 emoji 可能在截断处被切开并
  渲染为 U+FFFD，而一个已符合 120 码点预算的单元格仍会显示展开控件。两处预览现在
  共用 `core/utils/text` 中的 `truncateToCodePoints`（与
  `core/scheduled-tasks/format.ts` 的 `briefReason` 一致），按码点测量和截断，
  展开判定改用 `Array.from(value)` 计数。([#7503])

- **沙箱：** AIO 提供方的异步 acquire 不再在事件循环上检查线程的技能目录。此前每次
  线程 acquire 选择沙箱 ID 时，都会在事件循环上直接执行文件系统 `stat` 和路径解析；
  `DEER_FLOW_HOME` 位于较慢或网络存储上时会阻塞事件循环。现在这一步与 acquire 的
  其他步骤一样在工作线程中执行。([#7507])

- **运行时：** 确认恢复接管后回填终态事件。接管此前会在 Run 行上提交
  `status=error`，却不写入匹配的 `run.terminal` 证据。新增的
  `RecoveryTerminalPublisher` 把已提交的接管认领转换为一次性的
  `RecoveryTerminalTarget`，发布一条标记 `recovered` 的错误终态事件，并尽力
  回填 `RunManager` 过去会写入的零投递 `run.delivery` 回执。发布针对 Run 删除与
  身份漂移设有围栏（`RunEventLifecycleRejected` 映射为 `CONFLICT`）；DB 存储在
  活动事件会话中评估该护栏以避免二次池签出，memory 存储用按线程的锁为受保护的
  写入与删除加围栏，发布失败只记录日志、已提交的 RunRow 保持不变；定时任务运行的
  对账会发布相同的目标。([#7500])

- **项目：** 让 `read_file_chunks` 在文件 I/O worker 交接处可安全取消。
  取消项目文档读取此前存在三个不安全窗口：取消落在 open worker 完成与结果到达
  协程之间会泄漏句柄；在已准入的读取仍在运行时清理关闭就可能开始；重复取消
  会让调用方在 close worker 落定之前逃逸。现在已准入的 open/read/close 操作都用
  `await_drained` 门控，取消只在操作落定之后才被投递；
  worker 一返回打开的句柄就把它保存在一个列表单元中（清理关闭始终持有句柄，open
  失败则原样抛出 `FileNotFoundError`）；通过 `yield` 等待下一个分片
  仍可立即取消。([#7496])

- **持久化：** PostgreSQL 自动建库时把对端已建库视为成功。
  两个网关同时启动同一个缺失的数据库时，都会在 `_auto_create_postgres_db` 中
  执行 `CREATE DATABASE`，只有一个能赢；输掉的一方会以 `duplicate_database`
  （`42P04`）中止启动，尽管赢方的 catalog 行已提交、目标库已可用。该辅助函数现在
  通过共享的 `_has_sqlstate` 遍历器检查 SQLSTATE（沿 `orig`、`__cause__`、
  `__context__` 追溯，与旁边的缺库 `3D000` 检查一致），并记录数据库由对端进程
  创建，然后照常进入其重试；其余所有失败（包括权限不足）仍原样传播。([#7489])

- **调度器：** 手动试运行的启动来源在重试间保持稳定。
  手动试运行的合成排队行此前缺少 `scheduled_for`，且 `_launch_provenance`
  对手动触发使用当前时钟，因此稍后的队列排空重试会推导出不同的来源。该来源是
  `start_run` 每个 occurrence 幂等输入的一部分：重试要么与首次尝试冲突，
  要么提交了不同的请求。合成行现在携带已准入的 `scheduled_for`，
  `_launch_provenance` 对每种触发都读取 occurrence 时间，仅在 legacy 调用方
  未提供时回退到 `now`。([#7492])

- **网关：** 临时文件清理不再顶替调用方的结果。
  artifact 路由的 `_replace_artifact_atomically` 在 `finally` 中关闭暂存
  描述符并 unlink 临时文件，因此一个被锁定或已被移除的临时文件会把一次已发布
  artifact 的编辑变成清理错误；Lark CLI 的 `_write_json_file_atomic` 用裸
  `unlink` 也有同样问题。两者现在都改用 `cleanup_failed_atomic_write`：已发布
  场景保持静默，遗留临时文件无法删除时发出警告，且绝不让清理失败
  顶替写入的结果。([#7505])

- **前端：** 认证密码表单允许非 ASCII 的本地部分。
  登录、注册、管理员设置和修改密码表单此前依赖浏览器的 `type="email"` 约束校验，
  它会在提交处理器运行之前就拒绝任何非 ASCII 本地部分，因此通过 API、管理员或
  OIDC 创建的账号（后端身份 schema 有意接受这类地址）永远无法通过密码表单登录。
  这些表单现在是 `noValidate`，并在处理器中运行 `core/auth/email` 中宽松的
  `isValidEmail` 辅助函数（恰好一个 `@`、本地部分与域名非空、无空白，严格弱于
  后端接受的格式），提交去除首尾空白的地址，并恢复移除原生校验后会丢失的 JS 密码
  最小长度（登录为 6，注册为 8）。([#7498])

- **上传：** 编辑过的 markdown 伴随文件现在会失效。
  伴随文件的属主记录此前只包含 Markdown 的 device、inode、size 与 ctime，因此在
  Windows 上一次大小不变的就地编辑（那里 ctime 是出生时间）仍会通过校验，并把
  修改后的文件当作转换后的伴随文件提供。`markdown_identity` 现在还会携带
  `st_mtime_ns`，编辑过的伴随文件将无法通过 `resolve_companion` 校验；legacy
  四字段记录按失败关闭处理并带有自己的 debug 诊断，而不是被回填，重新上传或重新
  转换会登记新的关联。这些元数据检查能发现普通编辑，对能恢复时间戳的写入方则不
  保证内容完整性。([#7348])

- **检查点：** 将缓存的历史负载与状态读取方隔离。
  memory checkpoint 缓存的 `_copy_entry` 此前在缓存与读取方之间共享快照种子
  （只复制 writes 列表），因此读取方修改嵌套消息负载会污染之后用于物化检查点的
  种子。现在无论写入还是读取，条目都会被深拷贝，且复制在注册表锁之外进行，因为
  用户负载可能实现会重入缓存的 `__deepcopy__`；`set_many` 在复制前先检查
  `enabled`。整条目深拷贝在调用方线程上同步执行（包括事件循环上的
  `aget_many`），开销已注明随负载大小增长，且在 N 个检查点的热扫描中为
  O(N²)。([#7259])

- **前端：** 文档搜索现在在桌面端与移动端都可用。
  构建此前从未生成 Nextra 的 `<Search>` 所加载的 Pagefind 索引，自定义文档头部
  也不渲染搜索框：`pnpm build` 现在会运行 `search:index`（固定使用 pagefind
  1.5.2）写入 `public/_pagefind/`，落地页头部及其移动端抽屉接受一个可选的
  `search` 插槽，只有文档布局会填充它。每个页面的 `<html lang>` 会在建索引前
  根据其 `/{lang}/` 路由重写（根布局固定单一 lang，因此中文页面被当作英文分词，
  多字符词永远无法匹配），`DocsHtmlLang` 同步实际渲染的 `<html lang>`，让查询
  命中正确的索引；结果面板用应用 token 重新设置样式并保持在移动端抽屉之上，抽屉
  现在在结果导航之后而非之前关闭，不再在 Back 时重新打开，也不再与第二个屏幕外
  的 `<Search>` 竞争 Cmd/Ctrl+K。([#6715])

- **沙箱：** `write_file` 现在会拒绝本身就是工具输出省略占位符的载荷，并返回
  错误，提示模型用 `read_file` 读取目标路径并写入真实内容；不会写入任何内容，
  同步与异步工具都会预先执行该检查。该占位符正是预算中间件在发送给模型的
  请求中用来替换被后续操作取代的写载荷的内容，因此模型可能把它从自己的历史
  里复制出来并作为内容提交，用一个约 200 字节的占位符悄悄替换掉真实交付物
  (#7319)。匹配针对整个载荷进行（允许首尾空白），因此仅引用该措辞的载荷仍可
  写入；模板移至 `deerflow.constants` 的 `WRITE_ELISION_PLACEHOLDER_TEMPLATE`，
  由中间件与该护栏共享，二者不会漂移。([#7374])

- **技能：** `ppt-generation` 生成的演示文稿现在会遵循照片方向：`generate.py`
  在为每张幻灯片图片定尺寸并嵌入之前先对其运行 `ImageOps.exif_transpose`，
  因此携带 EXIF 方向元数据的照片不再横躺或镜像地出现在文稿中（PIL 解码时会
  忽略 EXIF 方向）。透明图片仍像以前一样保留 alpha 通道。([#7193])

- **配置：** 配置存储中的原子写入清理不再掩盖调用者的结果：
  `ManagedModelStore` 的密钥持久化与 `secret_file.py` 的
  `_create_exclusive`/`_publish_under_claim` 现在通过
  `cleanup_failed_atomic_write` 丢弃临时文件和未发布的认领，而不是
  `Path.unlink(missing_ok=True)`。此前 `finally` 块中的一次 unlink 失败会盖过
  真实结果——清理异常会替换掉中止写入的那个错误，或替换掉一次成功的发布。
  现在所有退出路径上的清理失败都会被记录并抑制。([#7279])

- **持久化：** 基于文件的智能体与托管子智能体存储中的暂存写入清理现在是
  尽力而为：`FileAgentStore` 和 `FileManagedSubagentStore` 通过
  `cleanup_failed_atomic_write` 丢弃暂存临时文件，而不是
  `Path.unlink(missing_ok=True)`，因此 `finally` 清理期间的 unlink 失败
  不再盖过中止发布的那次错误——也不会盖过一次成功的发布——而是被记录并
  抑制。([#7485])

- **中间件：** 恢复的工具输出保持普通的文件创建权限：当预算中间件从 blob
  存储把外置输出恢复到丢失本地副本的网关时，`_write_restored_output` 现在用
  排他的 `open(..., "xb")` 创建临时伴生文件，而不是 `tempfile.mkstemp`，因此
  恢复出的文件遵循与首次发布相同的 `0o666 & ~umask` 策略（外加文件系统默认
  ACL），而不是落成固定 `0600`、令不同 UID 的挂载沙箱读取者无法读取。
  摘要匹配的本地文件仍会被复用，不改动其权限。([#7390])

- **模型：** `PatchedChatDeepSeek` 现在会保留 Moonshot 的缓存创建 token 计数：
  `_create_chat_result` 以及流式 `messages-tuple` 路径上的
  `_convert_chunk_to_generation_chunk` 会在最终 usage 块上把原始 SDK 的
  `prompt_tokens_details.cache_write_tokens` 还原为
  `input_token_details["cache_creation"]`。锁定的 `langchain-openai` 1.2.1
  转换会读取 `cached_tokens`（映射为 `cache_read`）但忽略
  `cache_write_tokens`，因此 Kimi K3.1 等提供方的这一计数在进入用量日志之前
  就已丢失 (#7426)。([#7428])

- **前端：** 对话步骤现在会呈现工具的执行结果。结果消息报告出错的工具调用——
  通过 `status === "error"` 或 `deerflow_tool_meta.status === "error"` 判定，
  由新的 `core/messages/tool-error.ts` 辅助函数分类——会在其步骤标签上显示
  destructive 样式的“执行失败”徽标，而不是把失败藏进折叠的详情面板；Debug
  详情的载荷标签也使用同一分类器。定时任务步骤会显示等待中标签（“定时任务
  操作”/“暂停此定时任务”）直到收到有效的对象响应，而不是在发出请求时就宣告
  完成；缺失、非对象或携带 `error`/`code` 的响应会回退到失败标签。([#7465])

- **utils：** `output_name_candidates()` 中的五个带时间戳的回退名现在总是
  互不相同：到达回退列表时对 UTC 时钟采样一次，之后每次尝试都把它偏移
  一微秒，而不是每次 yield 都调用 `datetime.now(UTC)`。在时钟精度低于微秒
  时间戳的主机上（如 Windows 约 15 ms 的系统时间刻度），五个候选此前会重复
  同一个名字，捕获工具因此丢失重试并以
  `could not reserve an output filename` 失败。([#7071])

- **记忆：** DeerMem 更新器中，模型记忆更新响应里的超范围数字不再让整批
  归一化失败。非有限的 `extend_by_days`（`1e400` 会解析为 `inf`；`NaN` 也会
  出现）此前会在 `int()` 中抛出，并丢弃响应里的每一个有效事实——此类条目
  现在会被单独丢弃，而超出 float 范围的无界整数则以 int 形式透传，交由
  应用路径做边界约束。合并巩固的 `confidence` 同样如此：`float()` 溢出或值
  非有限时默认为 `0.9` 而不是抛出，且这一默认行为会记录日志，系统性错标
  尺度的模型依然可见。([#7442])

- **调度器：** `briefReason()` 在为结果通知缩短定时运行摘要时，现在按码点
  计数，而不是按 UTF-16 码元测量和切片。落在 emoji 代理对内部的 120 字符
  截断会留下渲染为 U+FFFD 的孤立高位代理，而增补平面字符会在预算中被双倍
  计数，导致本就放得下的摘要被缩短。([#7452])

- **技能：** 数据分析技能接受纯文件名的导出目标：`analyze.py` 的
  `_export_results` 现在把没有父目录的输出路径按当前工作目录解析
  （`os.makedirs(... or ".")`），而不是在 `dirname("")` 上抛出，因此
  `report.csv` 这类目标与嵌套相对路径（父目录会自动创建）和绝对路径一样
  可用；目标处已有的文件会被无警告覆盖。适用于 CSV、JSON 和 Markdown
  导出。([#7132])

- **技能：** 用户作用域的技能存储现在遵循 `skills.container_path`：
  `get_or_new_user_skill_storage` 会以解析后的应用配置为 `container_path`
  取初值（调用者显式覆盖仍然优先），`user_should_see_legacy_skills` 的
  kwargs 分支也以同样方式取初值。此前只有公共存储遵循配置的根目录，
  `UserScopedSkillStorage` 保留默认的 `/mnt/skills`，因此运维者一旦移动挂载
  根，容器注册表和技能激活就会在一个已不存在的挂载根下构建路径。([#6770])

- **脚本：** 在 stdio 编码无法表示其 ✓/✗ 字形与破折号的主机上（Windows 代码
  页、POSIX C locale、`PYTHONIOENCODING=ascii`），`sync_labels.py` 不再以
  `UnicodeEncodeError` 崩溃——该崩溃会在 `gh label create --force` 已经执行
  之后发生，留下只应用了一半的同步。`main()` 会在输出被重定向时把
  stdout/stderr 重新配置为带 `backslashreplace` 的 UTF-8（控制台保持其
  编码），`gh` 子进程输出则按 UTF-8 解码并使用 `errors="replace"`，与
  `scripts/support_bundle.py` 一致，失败消息不再被宿主 locale 破坏。([#7473])

- **沙箱：** `LocalSandbox.write_file` 不再改写它存储的每个文件内部的容器
  路径——翻译现在只适用于可执行内容，由 `_content_path_translation_applies`
  依据共享的 `is_code_file`/`is_code_path` 规则，外加沙箱自己的解释器后缀
  （`.awk`、`.sed`、`.lua`、`.r`、`.tcl`，宿主解释器会按路径打开它们）或
  头部带 shebang 的无后缀目标来判定。文档、数据文件和配置按原样存储；此前
  口述写入的 `README.md` 最终会含有宿主路径，而 `read_file` 又把改写掩回
  虚拟路径，导致智能体确认了文件并不包含的内容 (#7461)。无后缀 shebang 嗅探
  以 `O_NONBLOCK` 打开并做 `fstat` 常规文件检查，因此向 FIFO 追加不会阻塞，
  带后缀路径的分类不触碰目标文件。([#7462])

- **前端：** 后台“Conversation finished”通知的正文截断上限改为 200 个码点，
  而不是 UTF-16 码元。两个聊天页面此前用 `String#length` 和 `substring` 截断
  最后一条消息的文本，落在增补平面字符代理对内部的截断会留下孤立代理，通知
  将其渲染为 U+FFFD，而本就符合 200 码点的正文会被提前缩短。抽出的
  `frontend/src/core/notification/body.ts` 中的 `notificationBody()` 以
  `Array.from` 限定文本长度，预算内的正文保持完整，并在最后一条消息没有文本
  时返回“Conversation finished”回退。([#7474])

- **前端：** 修复工件面板中长工件列表的滚动：把 `chat-box.tsx` 中包裹
  `ArtifactFileList` 的裸 `<main>` 容器换成共享的 `ScrollArea`。面板此前没有
  滚动容器，超出可见高度的文件在桌面可调面板和移动端 Sheet 抽屉里都点不到；
  现在列表中的每个文件（包括最后一个）都可访问、可点击。新增一条 e2e 用例，
  在点击最后一个文件前先验证短列表与长列表两种场景。([#7284])

- **运行时：** 当所选检查点或当前 head 仍存在待处理的执行时，拒绝从更旧检查点
  发起的 delta 模式恢复，不再将该分叉线性化并静默丢弃这些工作。
  `_linearize_delta_checkpoint_resume` 在重写状态前会检查两个检查点的
  `__pregel_tasks` 通道值；对于 `Command(resume=...)` 输入，还会拒绝合成
  `__start__` 条目之外的待处理图节点，在任何状态写入之前抛出新的
  `CheckpointResumeRejected` 错误。由于什么都没有写入，工作线程随后会跳过
  检查点回滚与编辑重放补偿。
  全模式恢复以及无待处理执行的重放保持原有行为。([#7441])

- **沙箱：** 沙箱预热基准中的投机性预热获取改按事件状态分类，而非单调时钟比较。
  现在每次记录的获取操作都会在开始时从 `trace.tool_requested.is_set()` 捕获
  `precedes_tool_request` 标志，投机过滤器使用该标志，而不再比较
  `started < tool_requested` 时间戳。在时钟粒度较粗的平台（Windows）上，一次
  真正的预热获取可能与工具请求落在同一时钟刻度内，严格比较会把它误判为
  由工具触发；新增一个量化的单调时钟测试，固定这种并列情况的分类结果。([#7045])

- **线程：** `POST /api/threads` 现在会以 `422` 拒绝无法对应任何智能体的
  `assistant_id`。此前该值会被直接保存，之后读取该线程（`GET` 线程、状态、历史）
  都会返回 `500 Internal Server Error`，直到删除线程。修复前已这样保存的线程
  改为按主智能体的状态结构读取；从这类线程创建的分支不保存 `assistant_id`，因此使用
  主智能体。([#7445])

- **沙箱：** `LocalSandbox` 的 POSIX 与 Windows 命令运行器在 spawn 后失败时改为
  由单一属主清理管道 fd。异常路径现在只关闭 stdout/stderr 管道的读端，写端仅由
  `finally` 块关闭；此前 `Popen` 成功后发生失败会让两处代码关闭同一批描述符，
  第二次关闭可能落在其他线程已认领的描述符编号上。启动失败时还会 kill 并用
  有界的 `wait` 收割生成的子进程，同时抑制清理错误，从而保留原始的启动错误，
  而不是让子进程继续运行。([#7430])

- **沙箱：** 在配置加载时归一化 `container_path` 值中的尾部斜杠，同时覆盖沙箱
  卷挂载与 `skills.container_path`。`/mnt/reports/` 这类带尾部斜杠的写法此前
  会被 `VolumeMountConfig` 接受，只在 `LocalSandboxProvider` 构建路径映射时才被
  归一化，而沙箱工具的路径门禁比较的是原始配置值，因此对挂载的每一次
  ls/read/write/glob/grep/bash 访问都会以令人困惑的 `PermissionError` 失败；
  共享的 `normalize_container_path()` 校验器让两层使用同一种写法。归一化后
  为空的值——容器根 `/` 或空字符串——会在加载时被拒绝；此前空的
  `container_path` 会让门禁匹配所有绝对路径，把单个挂载的 `read_only`
  标志套用到所有路径上。([#7393])

- **渠道：** Windows 上运行时渠道配置 sidecar 文件锁改为重试等待，而不是约十秒后
  直接失败。该锁此前使用阻塞的 `msvcrt.LK_LOCK`，约十秒后就会放弃，把跨 worker
  争用表现为 `PermissionError`，而没有串行化它本应串行化的读-改-写周期；
  Windows 回退路径现在用 `LK_NBLCK` 获取锁，并通过 `retry_until_locked` 只对
  争用错误每 0.2 秒重试一次，像 POSIX `flock(LOCK_EX)` 一样无限等待，并在争用
  重试满 50 次后记录一条警告。`fcntl`/`msvcrt` 改为在模块级绑定，
  使回退分支可测试；新增的锁测试覆盖重试节奏、POSIX `flock` 行为以及真实的
  跨线程争用。([#6888])

- **配置：** 在 Windows 上删除包含只读文件的线程目录。
  `Paths.delete_thread_dir()` 此前直接调用 `shutil.rmtree()`，而 Windows 不允许
  unlink 只读条目（WinError 5），POSIX 只需要可写的父目录即可，因此
  `user-data/` 下只要有一个只读文件，整个线程就无法删除：
  `DELETE /api/threads/{id}` 返回
  500 "Failed to delete local thread data"，之后每次重试也都在同一文件上失败。
  遇到 `PermissionError` 时，调用方现在会先清除整棵树中的只读属性（跳过
  符号链接），再重跑一次 `rmtree`；其他错误，以及因为另一个进程打开着文件而
  始终无法删除的目录树，仍然会抛出异常，而不是被静默跳过。([#7446])

- **技能：** 数据分析 JSON 导出在打开目标文件之前拒绝非有限值。CSV/Excel CLI 的
  JSON 导出此前用 `json.dump` 直接序列化到输出，因此 `NaN`、`Infinity` 或
  `-Infinity` 值——包括嵌套在列表或结构体中的——会被写成标准 JSON 解析器
  拒绝的裸 token，且部分写出的文件会覆盖之前的结果。`_export_results` 现在先用
  `allow_nan=False` 序列化，成功后才写入，CLI 因此会报告错误并保留既有输出；
  有限数字、null 以及 `'NaN'` 这类文本仍然有效。([#7456])

- **控制台：** 在控制台用量细分中计入旧版运行的输入 token。早于每模型
  `token_usage_by_model` 映射的行会回退到该运行的 `model_name`，但此回退此前
  只累加总 token 数，因此旧版运行记录的 `total_input_tokens` 从未进入
  `ConsoleUsageModelBreakdown.input_tokens`，各模型的输入总量被低估。回退现在
  会把 `total_input_tokens` 与同一模型的较新用量桶一起累加，
  且不推断缓存命中。([#7411])

- **子智能体：** 从截断前完整记录的工具输出中判定 `tests_passed` 证据，而不是从
  有界的输出尾部判定。bash 执行收集现在会用 `summarize_test_output()` 对整个
  ToolMessage 计算 passed/failed/unverified 的 `test_summary` 戳记，并按工具
  调用缓存、跨流式块复用，因此滚出 1000 字符尾部之外的摘要——例如 `N passed`
  行靠前的超长 pytest 日志，或结尾的 TODO 堆栈和警告——不再抹掉测试证据；
  检查器消费该戳记，对旧条目仍保留只看尾部的旧检查。完整且一致的 Node 计数器
  优先于 `12 passed` 这类偶然的日志文本，而形态独立的各运行器摘要（pytest、
  Maven、Gradle、Go、unittest）仍会参与贡献。([#7407])

- **Provisioner：** PVC 模式下每个沙箱 Pod 只声明一次 userdata PVC，并在各挂载
  之间复用。设置 `USERDATA_PVC_NAME` 后，Pod spec 此前会把同一个 claim 先以
  `user-data` 发布一次，又为每个额外挂载和 Lark broker 凭据卷重复发布，而
  不支持为一个 claim 提供多份卷声明的 NFS CSI 驱动会拒绝这种做法。
  Provisioner 现在由 `_build_volumes` 发出唯一的 `user-data` 卷，让额外挂载与
  broker 挂载以各自原有的 `subPath` 和逐挂载的 `read_only` 标志指向它，凭据
  挂载仍仅限 broker；hostPath 模式保留各自独立的卷，且 `SKILLS_PVC_NAME` 必须
  是与 `USERDATA_PVC_NAME` 不同的 claim，因为不受限线程仍会声明单独的
  `skills` 卷。([#7274])

- **前端：** 后端接受、但前端更严格的格式检查不接受的邮箱账号（如
  `a&b@example.com`、`a@b.c` 或含 Unicode 的地址）现在可以正常进入工作区。此前这些
  账号的会话会显示网关离线界面，且只要存在一个这样的账号，所有管理员的
  “设置 → 用户”列表都会加载失败。([#7449])

- **图表可视化：** 在图表 CLI 中映射 `generate_spreadsheet`，并在任一生成失败时
  以非零状态退出。`SKILL.md` 已经会选用 `generate_spreadsheet`，参考文档也有
  记载，但 `generate.js` 的 `CHART_TYPE_MAP` 没有对应条目，批处理会对其报
  "Unknown tool"；现在它映射到 AntV 的 `spreadsheet` 类型。CLI 还会逐项跟踪
  失败——缺少 `tool` 字段、未知工具或图表服务请求失败——并在打印成功项的
  URL 之后以状态码 1 退出；此前这些错误只会记录到 stderr，
  进程以 0 退出。([#7395])

- **脚本：** 技能评审分析器子进程在管道两端都固定使用 UTF-8。分析器打印
  `ensure_ascii=False` 的 JSON，但父进程此前用环境 locale 编码解码其输出，
  子进程也继承环境的 stdio 编码，因此非 ASCII 的技能事实在 cp1252 的 Windows
  上会让评审流程崩溃（分析器内部编码失败），在 cp936 上则产生乱码。
  `review_env()` 现在为子进程设置 `PYTHONIOENCODING=utf-8` 与 `PYTHONUTF8=1`，
  父进程的 `subprocess.run` 则用 `encoding="utf-8"` 解码。([#7432])

- **钉钉：** 在缓存 access token 之前拒绝不可用的有效期。`expireIn` 为零、
  负值，或处于 300 秒刷新余量（`_TOKEN_REFRESH_MARGIN_SECONDS`）之内的任何值
  此前都会被原样接受，导致缓存 token 的过期时间落在当前时间或之前，每次调用
  都重新获取 token；非数值、无穷大或超大的值（`inf`、`10**400`）会在已处理的
  `TypeError`/`ValueError` 之外抛出 `OverflowError`，使 `_get_access_token`
  崩溃。这些情况现在都会回退到默认的 7200 秒有效期，token 在多次调用间只缓存
  一次；高于余量的有效期（如 301 秒）仍保留其计算出的过期时间。([#7450])

- **网页抓取：** Readability.js 静默退化时保留 `<a>` 链接。在 Windows 上，
  `simple_json_from_html_string` 子进程可能成功返回却给出未抽取的文档而非
  正文，而 pure-Python 回退会丢弃所有 `<a>` 目标，导致 `web_fetch` 产出没有
  链接的 Markdown。`ReadabilityExtractor.extract_article` 现在把抽取结果中
  出现的 `<body>` 或 `<title>` 标记——成功的抽取总会剥离它们——视为原始
  文档信号，并替换为已解析 HTML 的 `<body>` 内部内容，锚点因此以
  `[text](href)` 保留。输入净化的权威标签清点会豁免新的正文抽取正则
  所匹配的普通 HTML `body` 标签。([#7412])

- **知识：** 知识管理扩展现在接受大小写不敏感的上传媒体类型。
  examples/deerflow-extension-knowledge-management 中的 `POST .../files`
  处理器现在会先去除空白并把 `Content-Type` 头的媒体类型转为小写，再与
  `application/octet-stream` 比较；此前发送
  `Application/Octet-Stream; charset=binary` 或 `APPLICATION/OCTET-STREAM`
  的客户端即使请求体是合法的 octet 流也会得到 `415`。([#7397])

- **视频：** 视频生成技能保留参考图片的 MIME 类型，拒绝未识别的参考图片扩展名。
  `skills/public/video-generation/scripts/generate.py` 中的 Gemini 参考载荷
  此前为每个参考硬编码 `image/jpeg`，`_guess_mime` 对未映射的后缀会静默回退到
  `image/jpeg`。现在两个提供方都从文件名扩展名推导 MIME（`image/png`、
  `image/jpeg`、`image/webp`、`image/gif`；不区分大小写），
  缺少或不受支持的扩展名会在任何 API 提交之前抛出 `ValueError`，报出文件名
  与受支持的集合。图片字节既不校验也不转换，提供方侧的格式限制仍然适用；
  技能文档与 README 说明了这些限制。([#7340])

- **配置：** 在多次 `get_app_config` 调用之间固定显式指定的应用配置路径。
  `reload_app_config(config_path)` 现在把文件的绝对路径记入 `_app_config_source`
  固定项（与 `_extensions_config_source` 一致），`get_app_config()` 按该固定项
  解析，因此内嵌的 `DeerFlowClient(config_path=...)` 在工作目录变化后仍跟随
  显式指定的文件，而不是重新探测环境解析——此前环境解析可能把缓存切换到
  同级的默认配置，或在不存在环境配置时报错。固定项只在加载成功后才记录，
  无参数的 `reload_app_config()`、`reset_app_config()` 或 `set_app_config()`
  会将其清除；所有单例读取、重载、重置与注入都在新的 `_app_config_lock` 下串行
  执行，并发调用无法在另一个文件的固定项之下发布配置。([#7092])

- **上传：** 上传伴随记录的删除改为尽力而为。`unregister_companion` 与
  `invalidate_overwritten_upload` 的陈旧记录分支此前会放行删除属主记录时抛出的
  `OSError`——Windows 句柄仍被占用或挂载为只读时，一个结果本已确定的上传
  会因此变成失败请求。两条路径现在都通过 `_warn_record_removal_failed`
  辅助函数记录孤儿记录，该辅助函数自身的日志失败也会被抑制；遗留记录仍保持
  安全，因为 `resolve_companion` 会校验记录下来的来源身份，而不是解析到错误的
  伴随对象。([#7409])

- **记忆：** `scripts/load_memory_sample.py` 中记忆样本导入的备份每次运行唯一。
  备份此前仅以秒级时间戳命名，同一秒内启动的两次导入会静默覆盖较早的备份——
  而那是坏导入与记忆丢失之间仅存的一道屏障。单目标备份现在在复制前用
  `tempfile.mkstemp` 预留唯一的备份名（`{target.name}.bak-{timestamp}-...`），
  复制失败则移除该预留；`--all-users` 运行在替换任何用户记忆之前，先用
  `tempfile.mkdtemp` 在 `.deer-flow/memory-sample-backups/` 下创建备份根目录。
  文档说明备份会一直累积直至手动删除，且 POSIX 备份目录仅限创建它的操作系统用户
  访问。([#7418])

- **持久化：** 在已存在的数据库中 PostgreSQL 启动初始化失败时，现在会报告原始错误。
  此前 Gateway 会把任何包含 "does not exist" 的错误（例如迁移时缺少列或表）当作数据库
  不存在并执行 `CREATE DATABASE`，启动随之以 `database ... already exists` 或
  `permission denied to create database` 失败，原始错误也不会出现在 traceback 中。
  现在只有数据库确实不存在（SQLSTATE `3D000`）时才会自动创建。([#7410])

- **上传：** 同名冲突时绝不截断已存在的上传。共享写入路径
  `open_upload_file_no_symlink` 先以 `O_WRONLY|O_CREAT` 打开目标、再
  `ftruncate(0)`，重复上传 `report.pdf` 会打开并清空已存储的 `report.pdf`，
  并发的同名上传还会在同一个 inode 上产生竞态——Gateway 摄取管道早已拒绝覆盖，
  但内嵌客户端的 `copy_upload_file_no_symlink` 与渠道入口路径仍走这条会截断的
  打开。现在目标改用 `O_EXCL` 打开；遇到 `FileExistsError` 时通过
  `claim_unique_filename` 依据目录当前内容认领下一个空闲的 `_N` 后缀，
  并重试打开，两次上传分别落在 `name.ext` 与 `name_1.ext`、字节完好，
  且已存在的文件绝不被打开。`exclusive=True` 仍抛出
  `FileExistsError`；内嵌客户端与渠道入站文件响应现在报告字节实际落盘的名称
  （`filename`、`virtual_path`、`artifact_url`），而不是请求的名称。([#7388])

- **调度器：** 根据已处于终态的持久运行，对账仍在运行中的定时 occurrence。
  持久运行已提交终态之后完成钩子才失败（瞬时的数据库、观察者或通知错误）时，
  该 occurrence 会停留在 `running` 直到重启——循环调度停止触发，单次任务
  永远到不了终态的父状态，因为单实例的 `run_once` 只恢复过期的 launching 认领。
  新增一条非破坏性的 `ScheduledTaskRepository.reconcile_terminal_runs` 扫描：
  选出其关联 `runs` 行已处于终态（`success`、`error`、`timeout`、`interrupted`）
  且调度元数据匹配的运行中 occurrence，并通过既有的 `finalize_occurrence` 路径
  以该运行的状态、错误与目标判定收尾。每个候选都在自己的事务中提交，因此
  一条被污染的 occurrence 不会回滚整条扫描；活跃运行绝不会被接管，服务还会
  捕获剩余的扫描级失败，准入与队列排空照常运行。无 schema 变更。([#7269])

- **制品：** 制品注册表从工具结果捕获句柄时，CJK 直角引号「」/『』内的沙箱路径
  保持完整。`artifact_registry.py` 的引号分隔符表（`_REF_QUOTE_DELIMITERS`、
  `_REF_TRAILING_NOISE_CHARS`、`_REF_CLOSING_DELIMITERS`）认识 ASCII 引号、
  反引号、弯引号和 CJK 标点，却不认识 `「」`/`『』`，因此
  `已生成「/mnt/user-data/outputs/季度 报告.pdf」。` 会捕获到失效句柄
  `/mnt/user-data/outputs/季度`（路径模式在空格处停止），`已生成『…』。`
  则把闭引号 `』` 留在了 `real_ref` 里；任一句柄在后续读取时都会失败。直角引号
  现在注册为包裹符——成对的闭引号保留在文件名内，空格得以保留；未成对的闭引号
  会从裸词元中裁掉；以直角引号结尾的 URL 与引用也不再被切断。([#7377])

- **技能：** 合成 PowerPoint 幻灯片时保留透明度。ppt-generation 合成脚本此前把
  每张幻灯片图片压平成 RGB 并存为 JPEG，PNG 幻灯片插图（包括带 `transparency`
  条目的调色板与灰度图）的透明区域因此在成片中变成黑色。`generate_ppt`
  现在通过 `img.getbands()` 或 `img.info` 检测 alpha 通道，将这些幻灯片以
  RGBA PNG 嵌入，不透明图片仍走原先的 JPEG 路径；技能文档说明透明幻灯片图片
  会保留其 alpha 通道。([#7312])

- **沙箱：** 本地沙箱命令运行器在 `Popen` 失败时只关闭一次管道写 fd。
  spawn 失败时，`_run_windows_command` 与 `_run_posix_command` 会在 `except`
  块里释放全部四个管道 fd，随后又在 `finally` 块里再次关闭两个写 fd；繁忙的网关
  中，另一个线程可能在两次关闭之间认领被释放的描述符编号，于是第二次 `os.close`
  会静默命中一个无关描述符——可能是并发命令的捕获管道，也可能是 HTTP 套接字。
  `finally` 块现在只在 spawn 成功（`process is not None`）后关闭父进程的写端；
  清理逻辑捕获 `BaseException`，因此 spawn 中途的 `KeyboardInterrupt` 仍能将
  每个 fd 恰好释放一次。([#7394])

- **MCP：** 普通用户现在可以在“能力中心 → 插件”中安装钉钉、企业微信和 HubSpot。
  此前非管理员保存这些内置连接（包括之后编辑或启用）会返回
  `500 Internal Server Error`，因为个人连接检查读取了请求模型未声明的 `cwd` 字段。
  设置了工作目录的内置连接仍需管理员权限。([#7400])

- **网关：** 为 `GET /api/threads/{thread_id}/runs/{run_id}/events` 接受的
  运行事件类型过滤器加上上限。`list_run_events` 按逗号拆分 `event_types`
  查询参数后，不加限制地传给事件存储，因此携带任意长过滤器列表的请求会触发
  基数无上限的存储查询。超过 `MAX_EVENT_TYPE_FILTERS`（100）个值时，现在会先返回
  指明上限的 `422`，且在触碰存储之前完成；不超过 100 个值、缺省过滤器与
  存储调用本身均保持不变。([#7370])

- **脚本：** `scripts/configure.py` 现在先解析参数，再触碰文件系统。这个引导脚本
  此前完全忽略 argv，因此 `--help` 不打印用法，而是把引导流程当作副作用执行
  了一遍——在全新检出中创建 `config.yaml`、`.env` 与 `frontend/.env`——
  无法识别的标志也同样被静默忽略。参数现在经由 `argparse` 处理：`--help`
  打印用法并以 0 退出，未知标志以 2 退出，`make configure` 使用的无参数调用
  保持不变。([#7404])

- **技能：** 网络文件系统上不再每轮重建线程技能视图。投影出的 `/mnt/skills`
  视图此前用 inode、大小与时间戳元数据做新鲜度摘要，这些元数据在 NFS 等
  共享存储上会持续变动或延迟稳定，清单因此永远不匹配，每次沙箱获取都重新复制
  整个视图。新的 `_thread_view_signature` 改为对投影出的字节与布局做指纹——
  文件以有界分块读取并计算 sha256，符号链接按链接本身签名而不打开，目录位与
  可执行位也包含在内——同时 `_thread_projection_is_fresh` 仍比较源签名，并在
  下次获取时从规范技能修复被编辑的指令、缺失或被注入的文件以及已变化的链接。
  完整性检查现在会读取投影文件，较大的包会增加获取时的读取 I/O；
  `_THREAD_PROJECTION_POLICY_VERSION` 升到 2，一次性使旧清单失效。([#7333])

- **网关：** 在存储运行记录并调用图之前，为省略消息 ID 的运行输入补上消息 ID，
  使运行记录与图检查点携带相同的 ID，重新加入活跃运行的客户端得以对用户消息
  去重。带键请求以 `deerflow:run-input:{thread_id}:{idempotency_key}:{index}`
  上的 `uuid5` 派生稳定 ID，无键运行则获得新的 `uuid4`；调用方提供的 ID 与
  原始请求对象保持不变。幂等身份从补 ID 之前的输入计算，重试匹配也接受该形式，
  因此即使存储的输入现在持有网关签发的 ID，带键重试仍会复用其运行。滚动升级
  期间，较旧的网关 worker 可能以 409 拒绝这类重试。([#7349])

- **扩展：** 让 `dispatch_system_model_observation`、排空快照与
  `reset_extension_notify_loop` 在同一把 `_dispatch_state_lock` 上串行，使分离
  通知的准入与停机保持原子。此前停机可以在启用检查与 future 注册之间暂停观察
  并对 `_pending_dispatches` 拍快照，因此恰好在停机时提交的观察会躲过排空，
  并在循环被拆除时仍处于 pending。done 回调经同一把锁丢弃结果，但在锁外注册，
  因为对已完成的 future，`add_done_callback` 可能内联执行。([#7383])

- **示例：** 扩展示例的包测试重新通过。其测试用 registry 缺少
  `knowledge_provider()`，不再满足 `ExtensionRegistry` 协议，按 README 运行
  `pytest` 会失败。Extension Package Check 现在也会运行自带测试的内置示例的测试，
  因此破坏这些测试的契约变更会在其 PR 中失败。([#7364])

- **项目：** 在项目文档路由中，把移除暂存书架副本视为尽力而为：
  `_discard_staged_copy` 现在捕获 `OSError` 并记录警告，而不再让
  unlink 失败压过一切。此前移除失败（Windows 上句柄仍被别处持有、
  只读挂载）会从 `attach_project_document_to_thread` 的 `finally`
  中抛出，顶替端点的真实结果并跳过 `service.aclose()`，还把
  `upload_project_document` 与 `promote_thread_file_to_shelf` 的
  空文件 `400` 路径变成 500。残留的暂存文件仍归暂存清扫负责。([#7229])

- **脚本：** `dev_multi_instance` 现在在任何写入者运行之前就把目录或文件祖先
  拒绝为 `--out`，在 `main()` 中以 `parser.error` 失败并指明问题路径。
  `render-config`、`secrets` 与 `nginx-conf` 通过 `os.replace` 发布输出，因此
  已存在的目录此前会暴露为原始的 `PermissionError` 回溯，文件祖先则报
  `mkdir` 的 `OSError`——而此时写入者已经做了部分工作。这三个命令的
  `--help` 文本现在说明了该文件契约。([#7289])

- **浏览器：** 当目标页面返回 HTTP 400-599 而抓取服务本身报告成功时，Unbrowse
  抓取的页面现在会附带一条警告前缀，并在可用时包含上报的最终 URL；空页面错误
  也保留同样的状态详情，而不是只给一句 `Error: No content found`。此前对
  失败目标的抓取与成功抓取无法区分。([#7257])

- **技能：** 播客生成 CLI 失败时现在以状态码 1 退出并把诊断信息写到 stderr，
  而不是在 stdout 打印 `Error generating podcast` 并以 0 退出。SKILL.md 现在
  指示模型只在成功运行之后才展示 MP3，因为已存在的音频文件或新写入的转录
  文本并不能证明生成成功。([#7236])

- **项目：** 取消时也会排空书架暂存磁盘操作，使 `stage_document_bytes` 仍会
  关闭并 unlink 写了一半的文件。清理现在在 `BaseException` 上运行，每个
  `run_file_io` 步骤都包在 `await_drained` 中，且已打开的句柄在 worker 到
  调用者的交接过程中保持持有；等待下一个上传分块仍然可以取消。此前
  `asyncio.CancelledError` 会绕过 `except Exception` 的清理，客户端在上传
  中途放弃时会残留写了一半的暂存文件。([#7360])

- **CI：** `.github/labels.yml` 的注释改指 `triage.yml`，不再指向已删除的
  `pr-labeler.yml` / `pr-triage.yml` / `issue-triage.yml` 工作流；同时在
  `lint-check.yml` 中加入 `scripts/check_label_declarations.py`，当工作流
  使用了 `labels.yml` 未声明的标签时即失败。GitHub 在任一名称缺失时会以
  422 拒绝整批 `addLabels`，因此一个未声明的标签可能静默丢弃全部自动
  打标签。([#7328])

- **子智能体：** 当一条 `AIMessage` 携带多个同 ID 的工具调用时，父上下文
  快照不再把结果配错对。`ParentContextSnapshot` 现在把这样的 ID 标记为
  歧义且不可认领：其结果既不会完成重复调用中的某一个，也不会回落到复用
  该 ID 的更早待处理调用；歧义调用从快照中省略，而更早已完成且唯一的
  调用保留不动。此前最后一个重复项会在 `call_positions` 中赢得该 ID，
  结果可能被记到错误的调用上。([#7372])

- **网关：** 请求体格式错误的运行请求现在返回客户端错误，而不是
  `500 Internal Server Error`。此前 `config.configurable` 或 `config.context`
  不是对象、`assistant_id` 无效、`agent_name` 不是字符串，或 AI 消息的 `tool_calls`
  不是对象列表时，运行准入会抛出未处理的异常。现在这些请求在创建运行之前即返回
  `422`（消息问题返回 `400`）。在线程路由上，此前会被接受的 `config.configurable`
  取值 `[]`、`""`、`0`、`false` 或键值对列表，现在同样返回 `422`。([#7362])

- **上传：** `upload_files` 现在会报告被拒绝的附件，而不是静默丢弃：不安全的
  文件名与未命名的 multipart 部分都会记录到 `skipped_files`，`success` 表示
  至少存储了一个文件（`bool(uploaded_files)`）。此前两条丢弃分支都返回
  `success: true` 且 `files` 列表为空，因此前端阻止聊天发送的门槛会在缺少
  用户所需附件的情况下放行；全部被拒的批次现在失败，混合批次成功并列出
  被丢弃的内容。([#7165])

- **网关：** Gateway 关闭期间会关闭已初始化的沙箱提供方：`langgraph_runtime`
  退出且 MCP 会话池拆除之后，lifespan 在同一个 `finally` 内于工作线程上排空
  `shutdown_sandbox_provider()`，覆盖由工作线程工具调用首次创建的 AIO 沙箱。
  此前 Gateway 从不关闭该提供方，其沙箱会比进程活得更久。该钩子不会为了
  清理而初始化提供方，失败会记录日志且不阻塞 worker 退出。([#7347])

- **沙箱：** Tenki 的终止属主关系在提供方退役后仍然保留：待关闭的句柄会停放
  在 `_pending_closes` 中，由空闲检查器与后续的关闭流程重试，而不是关闭失败
  一次就被放弃；退役之后创建的沙箱由创建它的 worker 负责关闭，在途的获取
  会被计数并以 `RuntimeError` 拒绝。终态失败回调现在携带来源适配器
  （`expected_sandbox`），因此被替换一代延迟上报的失败无法注销 `acquire`
  已经重建的 scope。`shutdown()` 保持可重试，失败时抛出
  `_ShutdownIncompleteError` 并附上待处理获取与终止计数，而不是假装完成排空；
  atexit 包装器记录该警告但不带堆栈。`TenkiSandbox.close` 只在终止被接受或
  收到权威的已不存在错误时才标记为已关闭，因此含糊的传输失败仍可重试。([#7311])

- **技能：** 数据分析 JSON 导出现在拒绝结果列名重复的情况，抛出的
  `ValueError` 会列出重复的名称并建议使用 SQL `AS` 别名；CLI 会向 stderr
  打印一行简短的 `Error: ...` 并以非零码退出，已有的输出文件保持原样。
  此前重复的列在构建 JSON 记录时互相静默覆盖，每个名称除最后一个值外
  全部丢失。`main()` 现在还在 `finally` 中关闭数据库连接，因此拒绝时
  不会泄漏连接。([#7305])

- **智能体：** `read_file` 成功结果中的 JSON `error` 字段现在视为文档数据，
  工具消息标记为 `status="success"` 且 `source="content_analysis"`，而不是
  归类为工具错误。读取已保存的 API 错误响应不再记录一次失败的读取，也不会
  在启用可选的 `tool_progress` 护栏时阻塞后续读取；带错误前缀的显式读取
  失败仍然优先。([#7369])

- **技能：** 技能扫描器的 `shell-curl-pipe-shell` 规则现在从共享的
  `_SHELL_NAMES` 词表构建 shell 名称的交替分支，并把该集合从五种 shell
  扩到十种（新增 `ash`、`csh`、`ksh`、`mksh`、`tcsh`），因此
  `curl ... | ksh` 及其未列出的同类现在会产生该发现，而不是静默运行抓取
  到的脚本。此前下载管道匹配器硬编码了 `bash|zsh|dash|fish|sh`，而结构化
  的 `env` 回退读取 `_SHELL_NAMES`，尽管沙箱审计中间件早已把 `ksh` 算作
  shell；仅共享 shell 前缀的程序（`ashley`、`tclsh`）仍然不匹配。([#7378])

- **扩展：** 扩展与技能保存失败时的临时文件清理现在经由
  `cleanup_failed_atomic_write`，unlink 失败或日志错误不再顶替原始的发布
  错误。扩展快照回滚、受管 `plugins` 块重写、Gateway 技能归档上传副本及其
  安装后丢弃、自定义技能与按用户技能状态写入都走该路径；
  `_write_bytes_atomically` 在 `fdopen` 失败时关闭描述符，plugins 重写在写入
  前先记录临时路径，短写时仍能删除；上传路由在关闭 multipart 表单（抑制
  关闭错误）之前先丢弃归档，因此 `SpooledTemporaryFile` 的 flush 失败不会
  遮蔽安装结果。([#7164])

- **网关：** 线程状态更新（`POST /threads/{id}/state`）现在遵循请求体中的
  `checkpoint` 对象，而不只是已弃用的 `checkpoint_id`：校验其 `thread_id`
  与 URL 一致（不一致返回 400），并把 `checkpoint_ns` 沿状态访问器链传递，
  使更新可以指向子图检查点而不是总是根。仅改状态的变更图现在会显式绑定
  checkpointer（`CONFIG_KEY_CHECKPOINTER`），让请求的命名空间直接在图本身上
  读写；无法解析的命名空间或检查点返回 404；`title` 值只在更新指向根命名
  空间时才更新线程元数据，子图标题不再泄漏进对话标题。([#7115])

- **基准测试：** `bench_provider.py` 在 CLI 校验阶段拒绝负数 `--idle-timeout`，
  报错 `SystemExit("idle timeout must be nonnegative")`，且发生在创建任何提供方
  之前；基准测试 README 也说明了零值会禁用空闲回收。测试为三个已注册提供方
  （`opensandbox`、`boxlite`、`aio-docker`）固定了这一拒绝行为：任何提供方工厂
  被调用，测试即失败。([#7363])

- **沙箱：** 对端先完成同一次拆除时，AIO 沙箱隔离区拆除现在保持幂等：
  `retire()` 与 `retire_replaced_generations()` 通过 `_records()` 列出围栏目录、
  通过 `_drop()` 摘除记录，两者都把目录或记录缺失视为工作已完成。拆除互斥依靠
  TTL 租约而非锁，因此此前对端的 `retire()` 若落在存在性检查与列表之间（或列表与
  摘除之间），会让沙箱创建顶部未做包裹的 `_retire_absent_quarantine()` 调用抛出
  `FileNotFoundError`；而对端 `mark()` 仍打开着新记录做 `fsync` 时，Windows 下
  `PermissionError` 则有意保持为错误。([#7313])

- **前端：** 助手消息中的相对链接（如 `[Report](report.md)`）现在会解析到
  线程制品：在消息列表内，一个无 scheme、不以 `/` 或 `..` 段开头、且恰好后缀匹配
  一个制品的路径会在新标签页中打开它；匹配为零个或多个时渲染为不可点击的纯文本，
  而不是让浏览器把链接按聊天路由解析成损坏的 `/workspace/chats/<file>` 线程
  （网关返回 422）。制品列表经 `MessageArtifactPathsContext` 到达链接渲染器；
  澄清与 `present_files` 文本改用感知线程的渲染器；重新打开的线程会依据消息中
  的 `present_files` 调用重建制品列表，因为历史头部携带消息却不带 `artifacts`。
  ([#7356])

- **沙箱：** 本地沙箱现在在 spawn 时保存命令的进程组 id（`process.pid`，因为
  `start_new_session=True` 会让子进程成为组长），超时时会杀死这个已保存的组，
  而不是在 `_terminate_process_group()` 里再次调用 `os.getpgid()`。此前若组长在
  超时与杀死之间退出——这一窗口同样覆盖排空管道线程的启动——`getpgid` 会抛出
  `ProcessLookupError`，而同一个处理器恰好捕获该异常，超时处理随之降级为只杀死
  直接子进程，组的其余成员继续运行；现在只有真正消失的组才会回退到直接子进程。
  ([#7353])

- **事件：** 数据库运行事件存储把显式为空的 `event_types` 列表现在视为匹配不到
  任何事件的空过滤器，与记忆存储和 JSONL 存储保持一致；此前真值检查会丢掉
  `event_type IN (...)` 谓词，返回该运行的所有事件。`event_types=None` 仍表示
  不过滤。([#7352])

- **acp：** `invoke_acp_agent` 现在将 ACP 交换与智能体进程赛跑，智能体退出或
  关闭连接时快速失败，而不是等满 `timeout_seconds`（默认 30 分钟）并建议调大；
  在短暂的 `_EXIT_DRAIN_SECONDS` 宽限（让仍缓冲在 stdout 的响应到达）之后，它会
  报告退出码并指向安装与认证问题。该工具还会把智能体的 stderr 持续排空到一个
  有界的 8 KiB 尾部（`_StderrTail`）——固定版 SDK 以 `stderr=PIPE` 启动智能体
  且从不读取它，因此啰嗦的智能体若阻塞在下一次 stderr 写入上，也会以同样方式卡住
  调用——并在超时或退出时记录该尾部，同时不让它进入模型可见文本。([#7354])

- **评估：** 上下文快照基准的评分现在在所有取值比较处都区分布尔与数字：新增的
  `_same_value()` 辅助函数会拒绝 `false` 顶替 `0` 这类不匹配，并递归遍历字典与
  列表，取代原先只在 JSON 检查顶层捕捉布尔/数字混淆、在 Python 检查（包括输入
  变更检测）中完全漏掉的比较。`1.0 == 1` 这类普通数值相等保持不变。([#7358])

- **子智能体：** 在输出上限处被提供方截断响应（`finish_reason=length`、
  `stop_reason=max_tokens`、`MAX_TOKENS`、Responses `max_output_tokens`）的
  子智能体，现在会以 `completed` 加 `subagent_stop_reason=model_length_capped`
  到达主智能体，而不是干净的 `completed`；在该边界被截断的工具调用也不再带着
  残缺参数执行。`ModelLengthFinishReasonMiddleware` 此前只挂主智能体链，
  现在加入子智能体链，位于扩展之后、Safety 之前，按上下文 `run_id` 记录检测到
  的每个上限，并暴露 `consume_stop_reason`，让执行器既有的鸭子类型守卫收集呈现
  该上限；该值进入子智能体状态契约（Python 枚举、契约 fixture、前端白名单），
  标注为“模型输出长度上限”。([#7355])

- **沙箱：** 本地沙箱的 `glob()` 与 `grep()` 现在能搜索未映射的虚拟父目录——
  例如技能根目录，它只以按类别的挂载形式存在、没有聚合的宿主目录——方式是通过
  `_virtual_search_mounts()` 遍历每个显式配置的子挂载，并以虚拟路径返回匹配项
  （`find_glob_matches()` 与 `find_grep_matches()` 新增 `relative_prefix`），
  每个挂载做一次单条前瞻，使结果上限跨挂载保持全局。此前把虚拟父目录对宿主
  解析会让搜索失败，即使类别挂载确实存在；忽略规则仍在每个挂载内生效，损坏的
  挂载会以其虚拟路径告警并重新抛出，而不是遍历宿主父目录；已映射的根保持正常
  遍历。([#7338])

- **沙箱：** 沙箱审计中间件现在会拦截把进程替换作为第一个操作数交给解释器的命令
  （`bash <(curl url)`），它会把取回的字节当程序运行；此前只识别 stdin 重定向
  写法（`bash < <(curl url)`），因此操作数形式会让 `curl`/`wget` 取回的内容不受
  阻碍地穿过审计执行。该规则要求解释器（`sh`、`bash`、`python`、`perl`、`ruby`、
  `node`、`php`）处于命令位置，且替换（`curl`、`wget`、`base64` 或其他列出的
  可执行文件）作为其第一个操作数；前面带脚本参数（`bash script.sh <(curl url)`）
  时替换仍是普通参数，noexec shell（`bash -n <(curl url)`）也仍只做解析。
  ([#7290])

- **模型：** MindIE 提供方的转义换行解码现在同时保护波浪号围栏（`~~~...~~~`）与
  反引号围栏，一次性 `_decode_escaped_newlines_outside_fences()` 与流式的
  `_EscapedNewlineStreamDecoder` 都涵盖在内，波浪号围栏代码块内的字面 `\n` 不再
  变成真实换行。围栏只由自己的分隔符闭合；未闭合的围栏延伸到回复末尾，同时原样
  保留另一分隔符的一对完整匹配，与流式解码器一致；此前只识别反引号分隔符。
  ([#7264])

- **TUI：** 按 `Ctrl+C` 中断运行后再退出，不再卡在该运行仍在完成的步骤上。此前运行
  线程会在退出时被等待，TUI 已关闭但 shell 提示符一直阻塞，直到较长的工具调用或模型请求
  返回，再按 `Ctrl+C` 也只会打印 traceback。现在退出时会提示正在等待该步骤，并在其完成后
  关闭；再按一次 `Ctrl+C` 即可立即退出。([#7326])

- **目标：** 目标评估器的响应若正常结束（`stop` / `end_turn`）却不包含有效判定，
  现在会重试一次评估，而不是直接判定目标检查失败：`evaluate_goal_completion()`
  针对这种情况抛出新的 `GoalEvaluationFormatError`，显式拒绝以及长度/安全停止
  保持既有失败行为。工作线程只有在重读目标与检查点，并确认目标实例、检查点 id
  和可见对话签名均未变化后才重试。证据截断上限还会利用
  `MAX_GOAL_CONVERSATION_CHARS` 的剩余空间恢复缩短的用户输入，而不是在预算尚有
  余量时让长的用户行保持截断。([#7345])

- **上传：** 在截断前把缺失或非字符串的上传失败 `message` 强制转换为空字符串，
  这样省略该字段的网关或代理会给出干净的“Upload failed”错误，而不是在处理失败
  时抛出 TypeError。([#7342])

- **TUI：** 流式对话记录不再丢弃与已显示文本重复或在其基础上延伸的 token。此前增量
  按前缀合并，`ha` + `ha` 显示为 `ha`，`1` + `10` 显示为 `10`，以 Markdown 标记开头的
  回答还会丢失之后单独出现的同一标记（闭合的 `**`、列表符号、表格竖线、闭合代码块）。
  现在每个增量都按原样追加。([#7325])

- **制品：** 自由文本制品扫描保留带分隔符的沙箱路径整体，而不是在第一个空格处
  截断：旧的 `/mnt/user-data/\S+` 匹配在工具引用带空格的文件名时，会把第一个
  空格之前的前缀注册句柄，因此 `/mnt/user-data/outputs/quarterly report.pdf`
  变成 `/mnt/user-data/outputs/quarterly`，在 compact 或检查点重载后解析为空；
  单引号与反引号也以同样方式失败。`_classify_span` 按分隔符给每个候选分类——
  以直引号、弯引号或反引号开启且在同一行闭合的跨度会保留其中的空格并识别转义的
  分隔符；未闭合的跨度不产生引用，而不是留下截断的前缀；裸路径保持保守的空白
  边界，仍限定在单行与现有大小上限之内。([#7308])

- **记忆：** 在 `search` 与 `list_memories` 的 `_read_or_fallback` 内把记录
  转换为事实，让 Mem0 的 `read_policy` 同样覆盖记录转换失败：`categories` 或
  `metadata` 字段格式错误、或 `score` 非有限的记录，现在遵循配置的失败放开/失败
  关闭行为，而不是在客户端调用已经成功之后从读取中抛出异常。转换错误以
  `Mem0APIError` 呈现，指明出错的字段和净化后的记录 id（id 不是有界的
  `[A-Za-z0-9_-]` 字符串时显示 `<unavailable>`），且不回显远端字段值。([#7307])

- **记忆：** 将格式错误的 Mem0 HTTP 响应规范化为 `Mem0APIError`，使其受配置的
  `read_policy` 管辖：`Mem0Client._request` 现在还会捕获响应体解码产生的
  `UnicodeDecodeError` 和 `RecursionError`，并拒绝非对象 JSON 载荷；
  `_memory_results` 则拒绝非列表的 `results` 字段或非对象记录——这些形态此前
  会从下游 `.get` 调用中以 `AttributeError` 或 `TypeError` 的形式抛出，绕过
  失败放开的空结果回退。错误携带操作上下文，包括 `POST /v3/memories/` 列表
  操作的分页 `page`。([#7202])

- **前端：** 为 `useBrowserStream` 中的 Live Browser WebSocket 握手加 10 秒的
  `HANDSHAKE_TIMEOUT_MS` 定时器：停滞的升级现在会进入有界重连路径并关闭套接字，
  而不是无限等待可能永远不会到来的错误或关闭事件；已废弃的尝试会对迟到的
  `open`/`message` 回调加设围栏，使其无法接受输入或重置重连预算。面板以本地化的
  状态行区分 `handshake_timeout` 与通用的 `connection_failed` 关闭原因，并更新
  Live 按钮和空状态文本。([#7301])

- **模型：** Claude 提供方重试现在会遵循 HTTP 日期形式的 `Retry-After` 提示。
  `ClaudeChatModel` 此前会忽略日期形式的提示并沿用默认延迟，而错误处理中间件和
  OpenAI Codex 提供方各自保留私有的日期解析器；`deerflow/utils/retry_after.py`
  中新增的共享 `parse_retry_after_date_ms` 以 UTC 解析 HTTP 日期（把 naive 的
  asctime 形式当作 UTC），并以 24 小时的 `MAX_RETRY_AFTER_MS` 策略限定结果上限，
  三处调用点现在都使用它。([#7295])

- **前端：** 在令牌用量调试视图中，把仅含思考的 AI 步骤标注为“Thinking”而不是
  “Final answer”：`buildTokenDebugSteps` 此前使用 `hasContent`，它会把非空内容
  数组计入，即使其中每个块都是 Anthropic `thinking` 块，因此只携带推理令牌的步骤
  被归类为最终答案。现在改用 `extractContentFromMessage`，它会把 `thinking` 块
  映射为无可见文本。([#7175])

- **调度器：** 拒绝 `once` 计划中在任务时区里不存在的 `run_at` 与 `end_at` 墙上
  时间（即夏令时春季前拨的空档）并返回 422（`run_at` 为 `invalid_schedule`，
  `end_at` 为 `invalid_request`），而不是悄悄移动该时刻：naive 值会附加到任务的
  `ZoneInfo` 时区上，且 UTC 往返必须复现所提交的墙上时间。有歧义的本地时间保留
  较早的一次（`fold=0`），显式偏移量保留指定时刻，未变更的现有 `once` 定义在
  no-op 编辑时保持不变，而变更过的定义或将终态任务重新激活的 PATCH 会重新
  校验。([#7281])

- **沙箱：** 在 Linux/macOS 上本地文本修订失败时保留原文件，而不是在打开时截断：
  沙箱 `write_file` 现在通过已打开的描述符检查写权限（拒绝非普通文件），并暂存
  隐藏的 `.deerflow-write-` 兄弟文件，再通过 `publish_bytes_atomically` 进行
  原子重命名，因此写入失败时旧内容保持已发布状态，暂存也会被清理。新增的
  `file_revision_metadata` 模块会在写入内容之前，从源描述符转移属主、权限位、ACL
  （macOS）与 xattrs（Linux），并拒绝 setuid/setgid 位、macOS 文件标志以及与内容
  绑定的 `security.*` 特权，而不是把它们重新附加到新内容。追加模式与其他平台
  保留原有的就地行为，硬链接别名在 inode 替换后保留旧版本。([#7299])

- **沙箱：** acquire 发现 E2B VM 已不存在（缓存客户端已失效，或暖池中的 VM 在停放期间被
  回收）时，释放该 VM 的所有权租约。此前租约会一直保留并续约到 Gateway 关闭，每个被回收的
  VM 都会留下一个跟踪 ID 和一个持续续约的所有权键。([#7277])

- **Helm：** 每条 Secret 名称优先级链只编码一次：新增的
  `deer-flow.databaseUserSecret` helper（先取
  `postgresql.external.existingSecret`，再取 `postgresql.existingSecret`）
  同时供网关的 `DATABASE_URL`、postgres StatefulSet 的 `POSTGRES_PASSWORD` 以及
  `postgres-secret.yaml` 渲染门控使用，因此它们不会再解析到不同的 Secret。它和
  `redisUserSecret` 现在都改用 `default` 串联而不是 `or`——后者在值为假时也返回
  其最后一个操作数：此前 `existingSecret: false` 会渲染出字面名为 `false` 的
  Secret 引用，并跳过创建 chart 托管的 Secret，导致 redis StatefulSet
  无法启动。([#7291])

- **目标：** 把 Goal 无进展计数器改为基于新观察到的成功操作，而不是只基于评估器
  的文本进展键——后者只要可见证据变化就会重置，使一次运行可以在不触发自动暂停停止
  规则的情况下无限重复同样的工具工作。`observe_goal_operations` 把每个工具调用
  与自本轮发起输入以来的结果配对，按工具名、参数以及输出的哈希和字节数为成功操作
  生成指纹——排除仅用于 UI 的沙箱 `description` 参数；有工具活动的轮次没有产生
  新的操作哈希时，`compute_no_progress_count` 递增，纯文本轮次保持原有比较。带
  非零退出标记的 Bash 结果会被重新归类为错误，以纠正旧检查点上遗留的内容分析
  成功标记，且已见哈希会跨压缩与重启持久保存在 `last_evaluation` 中。([#7271])

- **认证：** OIDC 提供方以 `200` 返回非预期 JSON 对象的响应体（例如维护中的 HTML
  页面）时，SSO 登录与回调不再以 `500` 失败。discovery、token、JWKS 与 UserInfo
  响应体、格式错误的 ID token 头以及缺少可用端点的 discovery 文档，现在都走既有的
  `502` / `/login?error=sso_failed` 路径，被拒绝的 discovery 文档也不再被缓存。
  格式错误的 UserInfo 响应体会像 UserInfo 请求失败一样被跳过，不再让 ID token
  有效的登录中断。([#7258])

- **认证：** 把声明有误但签名正确的 JWT 视为格式错误，而不是泄漏
  `pydantic.ValidationError`：`decode_token` 此前只捕获 `jwt.PyJWTError`，因此
  缺少 `sub`/`exp` 的令牌会从认证路径以 500（或中断的 WebSocket 握手）抛出，
  而不是返回 `TokenError.MALFORMED` 和 401——这类令牌正是 OIDC state cookie 的
  形状：它共享 `jwt_secret`，且由公开的 OAuth 启动端点签发。
  `_verify_state_signed` 也有同样的缺口，现在对这类 cookie 返回 `None`，让
  `/api/v1/auth/callback/{provider}` 处理器应答 403；而同样缺少声明的过期令牌仍
  报告 `EXPIRED`，因为 `jwt.decode` 会先失败。([#7266])

- **渠道：** 把无法解码的渠道状态文件视为损坏：读取 `runtime-config.json` 与微信
  游标/认证状态的读取器此前用 `encoding="utf-8"` 解码，却只捕获
  `json.JSONDecodeError` 和 `OSError`，于是 `UnicodeDecodeError` 会逸出，阻止
  `ChannelService.start()` 启动任何 IM 渠道，中断一次性旧文件导入，并拖垮微信
  渠道自身的启动。`ChannelRuntimeConfigStore._load`、`_read_legacy_file` 以及
  `WechatChannel._load_state`/`_load_auth_state` 现在会在现有处理器旁边指名捕获
  `UnicodeDecodeError`，获得渠道存储已有的同一套损坏文件恢复：记录警告、使用内存
  回退，并把文件留在原地。([#7273])

- **脚本：** 对传给 `support_bundle --out` 的目录，改以 CLI 干净的 `error: ...`
  消息并以退出码 2 拒绝，而不是从 `zipfile.ZipFile` 内部抛出原始的
  `PermissionError` 回溯（Windows 上的失败形态）：
  `create_support_bundle` 现在抛出 CLI 已映射的 `ValueError`，且
  `--out` 帮助文本改为“Output zip file path”。([#7256])

- **工作区：** 不再从截断的工作区快照推断文件创建或删除：受 `max_scanned_files`
  限制的扫描会让缺失保持未知，因此 `get_changed_paths()` 只在前置快照完整时才
  把路径报告为已创建，且只在后置快照完整时才报告为已删除。此前，运行前已存在但
  落在运行前截断扫描之外的文件会被报告为由该运行创建，而落在运行后扫描之外的
  文件则被报告为已删除。扫描器现在还按排序顺序遍历子目录，使截断边界在前置与
  后置扫描之间可复现；当截断的运行前扫描得不到可证明的输出变更时，worker 会在
  `run.delivery` 回执中记录
  `verification_skipped=truncated_pre_run_snapshot`。([#7172])

- **记忆：** 把 `additional_kwargs` 中带 `hide_from_ui` 的人类消息排除在 Honcho
  记忆写入之外：这样的消息不会进入外发批次，除非 `should_keep_hidden_message`
  宿主钩子接受它——框架注入的上下文不再到达 Honcho 的服务端派生，而用户的正当
  澄清回答仍会到达。没有可调用钩子的独立构造会丢弃每条隐藏人类消息；抛异常的
  钩子只跳过该消息，并记录一条不携带消息内容或异常文本的通用警告。([#7159])

- **调度器：** 手动试运行时保留周期任务的 `next_run_at` 游标：
  `should_advance_schedule_cursor()` 把对周期任务的手动触发当作一次额外的运行，
  不得消耗下一次计划运行，因此存储的节奏在 runs 仓库中的启动、运行收尾与崩溃修复
  记账中都得以保留。此前每次启动都会从启动时间重算 `next_run_at`，一次手动试运行
  会把下一次自动运行推后一个完整间隔。一次性任务保留其既有边界语义。([#7209])

- **API：** 前端认证 fetch 包装器现在保留 `Request` 输入：`fetcher.ts` 此前只取
  URL 并转发 `{...init}`，用 `Request` 对象调用会静默丢失其 method、headers 和
  abort signal。现在只要 `init` 未覆盖，包装器就会从 `Request` 读取 `method`、
  `headers` 和 `signal`，把它们转发给静态演示解析器，并把原始输入而不是纯 URL
  字符串传给 `globalThis.fetch`。([#7254])

- **引用：** 提取引用来源时，行内代码遮蔽只作用于单个段落：`maskInlineCode` 此前
  在整个文档范围内配对反引号，不同段落里的两个杂散反引号因此组成一个 CommonMark
  永远不会渲染的 span，夹在中间的引用从 Sources 列表中消失，而被抢走的开引号还会
  让下文一个真正的代码 span 失去遮蔽。现在行内 span 在段落边界（感知 CRLF）以及
  CommonMark 使用的其他块边界处结束；围栏代码遮蔽也能识别嵌套在列表项与引用块中
  的围栏——感知标记的开围栏与闭围栏、相对容器的缩进、tab 展开后的列——此前它们
  只是碰巧闭合，让示例引用浮现成来源。容器前缀现在逐位置扫描，携带数千个引用标记
  的消息不再会触发指数级正则回溯而拖慢渲染。([#5876])

- **上传：** 原子写入的清理不再覆盖调用方原本的结果：上传伴随记录器以及 Lark
  broker 和 CLI 暂存路径现在通过 `cleanup_failed_atomic_write()` 释放临时文件，
  它会保留原始异常，并把关闭描述符与 unlink 变成只在失败时记录日志的尽力而为步
  骤。此前 `register_companion` 在 `finally` 块里 unlink 暂存文件，其中的
  `OSError` 会覆盖调用方本来要看到的错误，Lark 归档下载的网络错误也可能因清理失
  败而丢失。([#7200])

- **脚本：** `start-daemon.sh` 兼容包装脚本现在启动生产模式：它此前调用的是
  `serve.sh --dev --daemon`，而 Makefile 的 `start-daemon` 目标使用
  `--prod --daemon`，于是在期望后台生产启动的场景下，包装脚本拉起的是开发栈。包
  装脚本现在与目标保持一致，并仍然透传额外的参数。([#7261])

- **工作区：** 快照文本缓存在所有主机上都按字节一致地发布：扫描器以
  `newline="\n"` 写入，快照文本读取器以 `newline=""` 打开，解码后的 CRLF 内容经
  过缓存往返保持不变。此前的文本模式默认值在两个方向上转换换行符：在 Windows
  上，发布过程把每个 `\n` 重写为 `os.linesep`（把 CRLF 内容变成 `\r\r\n` 字
  节），而 universal-newline 读取又会无声地把 CRLF 归一化为 LF，损坏从缓存提供的
  文件文本。Windows workflow 现在会在触碰 `workspace_changes` 的拉取请求上运行文
  本缓存守护模块，而不是只在它的每周计划中运行。([#7110])

- **Helm：** 遵循用户托管 Secret 中的 `redis-password`：内置的 Redis StatefulSet
  此前只从 `redis.auth.password` 推断 AUTH 模式，于是同时携带 `redis-url` 与
  `redis-password` 的 `redis.existingSecret` 会在不带 `--requirepass` 的情况下启
  动服务器，而网关却按 URL 中的密码认证，两个探针也在无认证下 ping——Pod 报告健
  康，网关却无法连接。容器现在在运行时从选定的 Secret 读取可选的
  `redis-password` 键，仅在其非空时启用 AUTH，readiness 与 liveness 探针遵循同样
  的选择；只携带 `redis-url` 的 Secret 保持无认证模式，过期的
  `redis.auth.password` 不再胜过选定的 Secret。([#7161])

- **前端：** 让折叠侧边栏的导航在移动端保持可达：原有侧边栏在移动端只渲染一个模
  态抽屉，抽屉关闭时工作区便失去对话列表、插件与渠道导航，也没有可见的入口可以重
  新打开它。现在 `WorkspaceSidebarFrame` 在移动端抽屉关闭时保持挂载一条图标宽度
  的折叠侧栏，在同源导航时关闭抽屉以释放焦点陷阱，并把焦点还给打开者或侧栏的触发
  按钮；顶部触发按钮在移动端始终可见。同一时间只挂载一棵内容树，
  `ProjectsSection` 与 `RecentChatList` 跟随抽屉的展开状态而非保存的桌面偏好，
  Agents 页的头部操作也会在移动端视口内换行。([#7198])

- **沙箱：** 把映射路径替换进 PowerShell 命令时进行转义：本地沙箱此前把
  `/mnt/user-data` 容器路径解析成主机路径后原样拼接，于是包含空格或 PowerShell
  元字符（`$`、`&`、引号）的主机路径会破坏命令或被重新解析。
  `escape_powershell_path()` 现在会读取调用方的引号上下文——包括 here-string、
  注释与子表达式——在单引号字符串内把引号翻倍，在双引号与无引号位置用反引号转义
  元字符，同时保留通配符与调用方的收尾引号。沙箱命令解析器和
  `replace_virtual_paths_in_command()` 都应用它。([#7245])

- **客户端：** 发布转换生成的 Markdown 伴随文件时不再覆盖同名现有文件：只要调用
  开始时基名已存在，`upload_files` 就会把伴随文件写到该现有名称上，于是在
  `report.md`（用户所写或此前上传调用留下的）之后上传 `report.xlsx`，会覆盖那份
  Markdown 的内容。伴随文件现在总是以不覆盖方式发布，并登记字节实际落盘的名称，
  因此现有 Markdown 得以保留，新伴随文件取下一个空闲的 `_N` 名称；而重新上传文档
  仍会替换原上传，并获得新的伴随文件。([#7054])

- **运行时：** 保留被中断运行的助手输出：流式文本此前从未进入持久化历史，因为
  `llm.ai.response` 事件只由 `on_llm_end` 产生，而在生成中途被中断的运行永远不会
  触发它，持久化的消息历史因此丢掉了客户端已经看到的文本。现在工作线程在运行流式
  输出时累积主智能体的流式文本，一旦运行的结果为 `interrupted`，
  `RunJournal.record_interrupted_ai_responses()` 就把这些待定响应作为 feed 事件
  发出，并在元数据中标记 `interrupted` 与 `partial`；它们不进入检查点状态，隐藏
  消息会被跳过，回调已持久化的响应按消息同一性胜出。([#7153])

- **网关：** 历史搜索结果包含活跃任务消息：归档全文匹配此前带有固定的
  `LIMIT 8`，活跃消息只在其后追加，因此一旦有八条归档行匹配，同样匹配的活跃消息
  就被截断在结果之外。归档查询现在把上限作为参数传入，先收集活跃匹配并填满结果窗
  口，归档行再对它们去重，同一来源两边都有时优先采用活跃副本的文本。([#7169])

- **技能：** `music-generation/scripts/generate.py` 在触碰输出路径之前，先对
  MiniMax 音乐音频解码并做头部检查：hex 载荷提前解码，空字节会抛出 "MiniMax
  audio decoded to empty bytes"，没有 ID3 tag 头或 MPEG 帧签名（
  `_has_mp3_header`）的响应会抛出 "MiniMax audio does not have an MP3
  header"——这些都发生在创建输出目录或打开文件之前。此前畸形响应只在写入时才碰
  到 `bytes.fromhex`，那时 `open(output_file, "wb")` 已经截断了现有输出；有效的
  生成流程不变，签名检查只是健全性检查，不是音频解码。([#6688])

- **技能：** 把 `skill-creator` 的 `quick_validate.py` 对齐到运行时技能 schema，
  使其不再拒绝加载器接受的技能，并开始拒绝加载器丢弃的技能：`SKILL.md` 以
  `utf-8-sig` 读取（`utils.parse_skill_md` 同样如此，因此通过校验的 BOM 文件不会
  再破坏 `run_eval`/`run_loop`），frontmatter 分隔符可以携带尾随空白，并允许
  DeerFlow 字段 `argument-hint`、`required-secrets`、`secrets-autonomous`、
  `version` 与 `author`。`allowed-tools` 现在采用运行时解析器的形态规则（列表项
  非字符串、工具名为空、不匹配的右括号、未闭合的引号、未闭合的括号模式），
  `required-secrets`/`secrets-autonomous` 的形态也像运行时校验器一样检查；同时拒
  绝空的 `name`/`description`，并移除 `compatibility` 的类型/长度检查，因为运行
  时从不检查该字段。非字符串 YAML 键会在未预期键检查之前先字符串化，而不是在
  `sorted()` 中抛出 `TypeError`。([#7180])

- **沙箱：** 本地 `list_dir` 与 glob 遍历现在上报权限错误，而不是报告一个空的成
  功结果：`list_dir` 不再逐目录吞掉 `PermissionError`，`find_glob_matches` 给
  `os.walk` 传入一个 `onerror` 处理器，重新抛出 `_GREP_RACE_ERRNOS` 遍历竞态白名
  单之外的任何错误，因此只有瞬时的文件系统竞态仍会静默降级。
  `LocalSandbox.list_dir`/`glob` 把 `PermissionError.filename`/`filename2` 反向
  解析回容器路径，让 `ls_tool`/`glob_tool` 以 `Error: Permission denied:` 报告被
  拒绝的路径，而不是总是点名请求的根目录，自定义挂载的主机路径因此不会出现在消息
  里。([#7234])

- **反思：** `resolve_variable` 现在会在尝试任何导入或诊断之前，以路径格式的
  ImportError 拒绝畸形的变量路径。此前 `"json:"` 会走到 `getattr(module, "")` 并
  报告 "Module json does not define a  attribute/class"；`"json:loads:extra"` 把
  多余的冒号留在模块一侧，被误诊为缺失依赖，并给出不可用的 `uv add json:loads`
  提示；前导点路径会因 `import_module` 抛出的 `TypeError` 而崩溃（调用方只捕获
  `ImportError`）；杂散空白或末尾的点会让渲染出的提示给出 `json.`、`json ` 这样
  的发行版名。这些形态现在都得到同样的格式指引；格式良好的路径不变。([#7016])

- **脚本：** `scripts/run-with-git-bash.cmd` 现在从 Git 安装根目录定位 Git
  Bash，而不是假定 `git.exe` 的父目录持有 `bin\bash.exe`：包装脚本现在还会向上探
  测一层目录，因此把 `git.exe` 放在 `<root>/mingw64/bin` 的 PortableGit 与
  GitHub Desktop 布局能找到 `<root>/bin/bash.exe`，不再报告 "Could not locate
  Git for Windows Bash" 并破坏每一个运行仓库 shell 脚本的 Makefile 配方。
  `backend/tests/support/shell.py` 镜像同样的双根探测（`_git_roots`），shell 脚
  本测试套件在这些主机上不再跳过。([#7214])

- **调度器：** 在 `ScheduledTaskService._is_overlap_conflict` 中仅把
  `ConflictError` 与 `BusyThreadConflict` 视为可重试的重叠冲突。`start_run`
  对幂等键不匹配、线程/助手不匹配这类永久性失败同样会抛出普通的 HTTP
  409，而调度器此前会对任何 409 重新排队该次执行，重试一个永远无法成功的
  启动，直到 `scheduler.queue_timeout_seconds` 超时；现在普通 409 会把该
  次执行终结为失败，并把 409 原因持久化为失败详情。`BusyThreadConflict`
  改为在分类器内部导入，调度器模块因此在加载时不再依赖
  `app.gateway.services`。([#7196])

- **图片搜索：** DuckDuckGo 图片搜索失败现在作为搜索错误上报，而不是返回
  空结果：`_search_images` 把异常传播到异步边界，由 `image_search_tool` 返回
  `{"error": "DuckDuckGo image search failed: <type>: <message>", "query": ...}`，
  只有返回空集合才会得到 `No images found`。此前每种失败（缺少 `ddgs`
  安装、超时、限流）都只记入日志并被吞成 `[]`，模型会把一次失败的搜索
  当成查询没有匹配图片的证明；SDK 的 “No results found.” 哨兵仍按错误
  处理，因为 DDGS 9.14.1 在后端错过分发器时限时也会抛出它。([#6680])

- **MCP：** 控制认领在整个 poll 或 cancel 调用期间保持存活：每个控制操作
  在调用驱动程序之前先通过新增的 `renew_control_claim` 校验并延长自己的
  认领，并按 `mcp_tasks.lease_seconds` 的三分之一随心跳续约。此前，慢于
  认领租约的状态或取消请求，其快照应用会以过期为由被拒绝——终结性结果
  随之丢弃——另一个 worker 还可能在半路重新认领该行。现在，失败、超时或
  被拒绝的续约会终止本地调用；属主丢失围栏（`_require_control_lease`）
  阻止会吞掉取消的驱动程序保存后续快照或重试失败；
  `_apply_cancel_snapshot` 则丢弃针对已丢失租约写入的结果。取消认领事务
  以 `BEGIN IMMEDIATE` 取得 SQLite 写锁，两个延迟扫描便无法认领同一条
  到期行；排空中的调用保留自己的容量槽位，并在子任务落定之前经由
  `exclude_task_ids` 排除在后续认领之外。没有 schema 迁移或新增配置；
  `mcp_tasks.lease_seconds` 仍是崩溃恢复窗口，而不是远程调用超时。
  ([#6780])

- **渠道：** 渠道线程绑定存储对无效 UTF-8 的恢复方式与畸形 JSON 相同：
  `backend/app/channels/store.py` 中的 `_read_legacy_file` 现在会捕获
  `UnicodeDecodeError` 并套用调用方的 `on_corrupt` 策略，因此 SQL 迁移会
  警告并跳过该文件（保持文件原样，让渠道得以启动），内存 JSON 存储则
  警告后以空状态启动，并在下次写入时替换该文件。此前无法解码的
  `channels/store.json` 会以未处理的 `UnicodeDecodeError` 冲出存储加载，
  而不是降级运行。([#7233])

- **harness：** Lark 设备授权改由一个归流程代际所有的 single-flight 登录
  运行完成：第一个 `/lark/auth/complete` 轮询为每个 (user_id, generation)
  启动一个后台 `lark-cli auth login`，后续轮询附加到该运行上，因此
  `wait_timeout_seconds` 只约束调用方的等待（504 契约不变），绝不会杀掉
  子进程。此前每次轮询都在该超时下运行 CLI，若在一次性设备码已兑换之后、
  凭据持久化之前杀掉进程，整个流程就会搁浅——之后每次轮询都以
  “device_code is invalid” 失败。已结束运行的结果在 120 秒内仍可附加；
  推进代际或重发设备码会放弃旧进程；持久化的标记/结果文件（属主 pid 加
  启动时间，附 10 秒的属主存活发布宽限）让另一个 worker 能附加到已完成的
  尝试，而不是重新拉起一个已兑换的设备码。凭据树遍历能容忍在加固中途
  消失的条目，结果发布在凭据锁下串行化。([#7182])

- **浏览器：** Browser Live 视图转发按键时保留 Shift 和 Alt 修饰键：
  `browser-view-panel.tsx` 现在在 ctrl/meta 之外同时传递 `shiftKey` 和
  `altKey`，`decideBrowserKeyInput` 则用 `keyChord` 为单字符组合键和转发
  的命名按键组装完整组合键。此前组合键会被折叠成单独的
  `Meta+X`/`Control+X`，命名按键则被裸转发，Shift+Enter 或 Alt+Arrow 这
  类快捷键在到达页面之前就丢了修饰键。([#7213])

- **脚本：** `scripts/cleanup-containers.sh` 现在只停止名字确属沙箱的
  容器。Docker 的 `name=` 过滤器匹配子串，
  `--filter "name=deer-flow-sandbox"` 可能停掉名字里恰好含有这段文字的
  无关容器；脚本现在查询 `deer-flow-sandbox-`，并在停止前只保留匹配锚定
  的 `"$PREFIX"-*` 模式的名字；Apple Container 路径改用 `startswith`
  匹配 `configuration.id`，不再做子串测试，并经由环境变量传递前缀，
  而不是字符串插值。名字中其他位置带有该前缀的容器不会被触碰。
  ([#7189])

- **工作流：** 顺序 Agent 交接的任务输入现在可以使用与文件引用任务相同
  的 16,000 序列化 JSON 字节上限（即
  `examples/deerflow-extension-workflows/.../service.py` 中的
  `AGENT_TASK_BYTES`）；普通 Agent 任务此前上限 8,000 字节，无法在附带
  一条简短指令的情况下把已保存的 12,000 字节步骤输出传给下一个 Agent。
  步骤输出仍以 12,000 字节为上限（`AGENT_OUTPUT_BYTES`），JSON 转义计入
  两个上限，超限任务仍会在准入前被拒绝。([#7231])

- **GitHub 研究：** `get_readme` 与 `get_file_content` 在抓取失败时现在
  抛出 `GitHubAPIError`，而不是返回 `[README not found: HTTP 404]` 这类
  标记字符串。此前每次失败都以字符串形式到达调用方，由 `main()` 打印到
  stdout 并以退出码 0 结束，限流运行、仓库缺失与真正的 README 正文在
  stdout 阅读者看来无法区分。现在失败会进入 CLI 既有的异常处理器，在
  stderr 上指明操作、`owner/repo` 目标、文件路径和 HTTP 状态，并以退出码
  1 结束，成功通道保持为空；成功抓取的行为不变，403 限流不再被误读为
  仓库缺失。`requests` 传输与 `urllib` 回退以相同方式抛出。([#7221])

- **MCP：** 使用 OAuth `refresh_token` 授权的 MCP 服务器，在提供方轮换 refresh token
  （Auth0、Okta、Google）时，跨 Gateway 重启、工具缓存重置、个人连接的多次运行以及多个
  Gateway 实例都能继续工作。此前令牌只保存在进程内存中，每个新进程或新 manager 都从配置里
  的 refresh token 重新开始，而该 token 已被第一次刷新消耗，于是得到 `invalid_grant`。
  当 `database.backend` 为 `sqlite` 或 `postgres` 时，每个连接的 access token 与最新的
  refresh token 现保存在新表 `mcp_oauth_tokens`（迁移 `0047_mcp_oauth_tokens`）中，用
  `DEER_FLOW_CREDENTIALS_KEY` 加密，按部署级服务器或个人连接的所有者分别建键。刷新前先重读
  该行，并以短租约（token 请求进行期间持续续约）加版本号比较交换（compare-and-set）认领，
  因此并发实例只调用一次 token 端点并采用彼此的结果；未能写入的轮换结果会被保留，并在下次
  刷新前先写回。修改配置中的种子、token 端点、client、scope 或 audience 会从配置
  开始新的令牌链。`client_credentials` 令牌仍留在进程内。保存 MCP 配置时会删除配置中已不存在
  的连接所存的令牌；refresh token 被拒绝时，工具调用会报出要求重新配置 refresh token 的错误
  （若本实例无法解密其他实例存下的令牌链，还会提示所有实例需要相同的密钥）。声明多实例部署且启用了
  `refresh_token` OAuth 服务器时，缺少 `DEER_FLOW_CREDENTIALS_KEY` 现在会拒绝启动。
  ([#7207])

- **渠道：** 每个 IM 渠道 JSON 状态写入都固定 `encoding="utf-8"` 与
  `newline=""`——涵盖 `JsonChannelStore._save`、
  `ChannelRuntimeConfigStore._save`、`BuzzSeenEventStore._write_snapshot`、
  Discord 线程映射以及微信游标和认证状态写入器——并以显式 UTF-8 编码
  读回 Discord 的线程存储。此前这些调用继承平台 locale 与换行翻译，
  Windows 上持久化的状态带着 CRLF 行尾和按 locale 编码的文本，非 ASCII
  的渠道、线程和用户 ID 在 locale 不同的主机上可能无法编码或解码。新增
  一个基于 AST 的测试，在各写入器/读取器调用点所属的方法内固定这些
  关键字参数，未固定的调用无法藏在无关的模块级设置后面。([#7228])

- **配置：** `doctor.main` 与 `setup_wizard.main` 在开头以
  `errors="replace"` 重新配置 stdout，保留该流的原有编码，让旧式 locale
  终端和管道（Windows cp936、ASCII）能完成健康报告与安装流程，而不是在
  `✓` 这类状态符号上以 `UnicodeEncodeError` 中止；`reconfigure` 调用对
  缺少该方法的内嵌流做了保护。`configure.py` 还从成功行中去掉了 `✓`，
  新增的子进程测试在 ascii、cp1252、cp936 和 utf-8 stdout 下驱动这三个
  脚本。([#7102])

- **渠道：** 钉钉上传同步完成后释放独立临时沙箱：向共享的 `sandbox_files`
  同步传入 `release_on_last=True`，与飞书一致——最后一次沙箱操作之后
  释放执行持有者，改为向提供方请求释放，而不是滞留沙箱。此前钉钉保留
  其不释放的持有者行为，每次向未挂载的沙箱上传都会留下一个独立临时
  沙箱。挂载沙箱与面向并行运行的共享客户端保护保持不变。([#7203])

- **社区工具：** 拒绝 LightRAG 与 RAGFlow 的 `knowledge_search` 数值设置中的
  布尔值，不再静默把 `true` 当作一秒超时、一条结果或一个字符的输出。无效设置返回
  现有的配置错误。([#7042])

- **上传：** 请求取消期间，文件系统操作与资源所有权仍作为整体处理。暂存、转换、
  发布和远程同步会在完成或回收各自资源后才释放沙箱租约，避免孤立文件与清理竞争。
  ([#7170])

- **检查点：** 在运行成功完成后、释放线程的收尾屏障前执行保守保留策略。在检查点
  写锁下至多删除一个尾部的纯耗时元数据叶节点，保留祖先、兄弟分支与待处理写入。
  ([#6051])

- **沙箱：** 在 AIO、BoxLite、E2B、OpenSandbox、Tenki 及共享生命周期中统一用
  单调时钟测量暖池空闲时长，包括 reset 路径，避免系统时钟校正误删新沙箱或保留
  已过期沙箱。绝对创建时间仍使用系统时钟。([#7035])

- **目标：** 遇到 `loop_capped` 硬停止后不再自动续跑，保留活跃目标以供后续用户轮次
  继续。目标栏、定时历史与 IM 通知都能识别该停止原因。([#7167])

- **渠道：** 在渠道状态、运行时凭据与微信持久化中，把暂存文件关闭、删除及警告日志
  作为相互独立、尽力执行的清理步骤。清理失败不再替换原始保存错误或跳过剩余清理。
  ([#7106])

- **上传：** 保留文档大纲标题中独立的粗体片段，例如 `**Revenue** and **Profit**`，
  不再把它们误认为包裹整个标题的一对标记而留下损坏的 Markdown。([#7150])

- **技能：** 在数据分析 Markdown 表格的表头与单元格值中，一致地转义反斜杠、竖线
  和换行。CSV 与 JSON 导出保持现有行为。([#7163])

- **Helm：** 在通用线程路由之前使用专门的 nginx 浏览器流路径，转发 Live Browser
  WebSocket 升级，保留 `Upgrade`/`Connection` 请求头与长连接读取超时。([#7148])

- **项目：** 即使暂存清理或警告日志也失败，仍保留超大上传的响应、发布错误，以及
  对已提交书架文档的恢复。([#7141])

- **记忆：** 在读取错误分支返回前隔离无法按 UTF-8 读取的记忆摘要，避免后续保存覆盖
  原始字节的唯一副本。([#7076])

- **TUI：** 接受斜杠命令与参数之间的制表符和换行。粘贴的技能任务保留原有缩进与
  换行，内置命令优先级与保留名称不变。([#7117])

- **模型：** 某个凭据来源不可用时继续查找。空白 Claude 环境变量令牌不再遮蔽有效的
  文件凭据，无效 Codex 令牌字段也不再掩盖另一种有效布局。([#7140])

- **记忆：** 抽取繁忙时按到达顺序保留连续的紧急压缩前快照，不再覆盖更早的待处理
  消息。普通累积更新仍会合并。([#7152])

- **Codex：** 在提供方重试中遵循有效的 `retry-after-ms` 和 `Retry-After` 提示。
  无效、非有限或超过 24 小时的提示回退到现有指数退避；重试状态码与次数限制不变。
  ([#7151])

- **前端：** 重连后将仅包含思考的 Anthropic 步骤恢复到其用户消息之后。已完成答案
  的边界现在由可见内容决定，不再依据非空内容数组。([#7144])

- **存储：** 通过现有导入器与子类校验接受单模块 `module:Class` 自定义 blob 后端
  选择器，与已支持的点号形式一致。([#7017])

- **Docker：** 开发环境的 Kubernetes provisioner 改为通过 `provisioner` Compose
  profile 按需启用。Docker 包装脚本仅在 provisioner 沙箱模式下启用它，停止时仍会
  将其移除。([#6948])

- **skill-creator：** 独立校验可选 timing 文档及每个令牌/耗时字段。格式错误的测量
  会发出警告并使用现有回退，不中止基准测试，也不丢弃其他有效测量。([#7078])

- **记忆：** 读取标准事实 Markdown 时支持 UTF-8 BOM，避免将有效的手工编辑事实
  误判为缺少 YAML front matter。([#7116])

- **子智能体：** 即使流清理不响应取消，也在配置的执行期限到达时发布 `TIMED_OUT`。
  清理继续受监督，资源/容量围栏保留到拆除完成，并在有界的尾部窗口内收集晚到的
  令牌用量。([#7053])

- **前端：** 即使 HTTP 状态是 200，也拒绝携带 `success: false` 的上传响应。停止
  发送对话并保留草稿及附件以供重试，不再缺少被拒文件却仍启动运行。([#7122])

- **模型：** 根据当前提供方与端点判断是否复用已保存密钥，撤销连接编辑后不再发送
  空密钥或删除已有凭据。仍可显式移除密钥。([#6813])

- **浏览器：** 即使文件描述符关闭、临时文件删除或诊断日志也失败，仍保留原始截图
  发布错误或中断。清理步骤继续相互独立、尽力执行。([#6871])

- **运行时：** 生产者在持久化终态与完成流之间退出时，恢复 Redis SSE 与 `/wait`
  消费者。令牌围栏保护的生产者租约和第二次空心跳保护晚到的尾部帧。恢复默认关闭，
  由需要重启生效的 `stream_bridge.producer_lease_recovery_enabled` 控制；在所有
  Gateway 启用前，需先排空旧写入者及启用该功能前的运行。([#7093])

- **配置：** 接受运维编写的环境变量与密钥文件开头的 UTF-8 BOM，保留有效变量及
  凭据，不重写文件，也不放宽对格式错误密钥的检查。([#7112])

- **受管模型：** 对官方 DeepSeek 端点，将通用的 `minimal` 推理强度映射为 `low`，
  并明确公布其支持的强度选项。第三方端点契约保持现有行为。([#6717])

- **流式传输：** Memory 游标恰好是已知最后一个被淘汰的事件时，重放仍保留的后继
  事件，避免误报重放缺口。无法验证的游标与确实缺失后继事件的情况仍需缺口恢复。
  ([#6812])

- **运行时：** 发布完成元数据前要求可归属到本写入者的终态写入确认，对过期属主设置
  围栏，并按运行隔离租约续期工作。阻塞的 Store I/O 不再饿死其他运行，晚到结果也
  无法恢复已丢失的所有权。([#6919])

- **记忆：** 两种存储实现都接受带 UTF-8 BOM 前缀的 DeerMem 摘要，不再对有效 JSON
  报告损坏或将其隔离。真正格式错误的摘要仍按现有方式处理。([#7084])

- **GitHub 研究：** 按 `HEAD` 解析仓库树，由 GitHub 选择实际默认分支，不再从
  `main` 回退到可能过期的 `master`。([#7074])

- **前端：** 缓存成功的记忆创建、更新、导入、删除或清空结果前，取消过期查询，避免
  较早的后台响应在界面上撤销已确认的修改。([#6959])

- **MCP：** 将持久任务已移除、禁用或因其他原因无法解析的服务器连接视为永久失败，
  不再针对不存在的连接无限重试轮询与取消。([#7058])

- **前端：** 重试失败的自定义智能体设置保存，只有确认保存并回读成功后才报告创建
  成功。重试耗尽后恢复空闲的“保存”状态，并显示本地化错误反馈。([#6628])

- **技能：** 在重名文件与工作表、带引号的路径、SQL 改写和缓存查找中保留数据分析
  来源身份。有效的 SQL 字面量、CTE 与别名保持原意，不再被来源名称替换误改。([#6739])

- **工作区：** 跳过哈希读取时消失的文件并继续生成快照，保留文件变更记录与产出
  检查。权限及其他 I/O 失败仍作为错误处理。([#7057])

- **前端：** 子任务历史中的满页未推进游标时停止分页，丢弃该页并返回已获取的有效
  前缀，不再反复重试或丢失前面的步骤。([#6729])

- **前端：** 编辑消息时，输入法组合输入期间的 Escape 与 Ctrl/Cmd+Enter 交由输入法
  处理，避免意外取消或提交。([#6768])

- **crawl4ai：** 对非对象的 HTTP-200 载荷及非字符串 Markdown 字段返回稳定的响应
  格式错误，不再暴露原始 Python 属性错误。([#7065])

- **技能：** 为激活、自定义技能回读与装配哈希读取 `SKILL.md` 时剥离开头的 UTF-8
  BOM，让模型可见内容和内容指纹与解析器保持一致。([#6984])

- **记忆：** 在结果数量限制之前应用 Honcho 类别过滤，不再把未过滤的命中标成请求
  指定的类别。([#6981])

- **智能体：** 将默认及具名智能体的 `SOUL.md` 内容插入系统提示词前，剥离开头的
  UTF-8 BOM。([#7061])

- **记忆：** 在逐条归一化边界丢弃置信度超出 `[0, 1]` 的抽取事实，避免一个无效评分
  导致整个更新失败，并反复抽取同一批消息。([#6971])

- **沙箱：** 对字面 `grep` 模式搜索长行，不再沿用正则长行保护而漏报命中。现有的
  文件、二进制、符号链接、摘要与结果限制仍然适用。([#6969])

- **skill-creator：** 即使 grading 已提供耗时，也保留实际记录的令牌数，包括零。
  仅在令牌测量缺失或为 null 时使用输出字符数回退。([#7033])

- **模型：** 推理契约路径容忍非映射的 `when_thinking_enabled.extra_body` 值，避免
  每次构建模型都因属性错误而崩溃。([#7039])

- **制品：** 在捕获的路径与 URL 内保留配对的 ASCII `()`、`[]` 和 `{}` 分隔符，
  同时继续剥离正文中未配对的结束符，让持久句柄解析到原始引用。([#6967])

- **searxng：** 将格式错误的 HTTP-200 搜索载荷收敛为格式错误，不再返回原始 Python
  异常或误导性的空结果。有效搜索结果仍然可用。([#6931])

- **harness：** 将延迟 MCP schema 提升限定到当前真实用户轮次。新轮次会把此前提升
  的 schema 重新设为延迟状态，同轮次的发现、执行、并发提升合并与审计保持一致。
  ([#6977])

- **智能体：** 工具组实际更新并移除知识访问时，清除继承的 `knowledge_scope`，避免
  下一次运行因 422 失败。显式 API 范围值仍优先，无关更新保持原状。([#6995])

- **运行时：** 为每次运行持久化实际解析出的模型名，包括默认选择和回退，只在已存
  名称发生变化时写入。运行历史不再保留缺失或仅为请求值的模型名。([#6980])

- **tencent-wsa：** 看似数字的配置字符串无法转换为整数时，回退到默认结果数，同时
  继续接受有效的非 ASCII 十进制数字。([#6973])

- **调度器：** 恢复过期启动时，在父任务与执行实例锁下重新检查租约是否有效。即使
  较早的恢复扫描曾观察到过期，新认领仍保留执行槽位和行状态。([#6975])

- **沙箱：** 上报本地 `grep` 采样、打开与读取失败，不再把无法读取的文本报告为
  无匹配。预期的文件消失仍可跳过，权限及其他 I/O 失败则成为工具错误。([#7004])

- **检查点：** 逐条跳过无法序列化的 Redis 历史缓存条目，继续写入其他有效条目。
  可选缓存不再中断权威历史操作，日志也不包含序列化异常文本。([#7014])

- **前端：** 初始运行流在首个持久检查点之前遇到重放缺口时，保留已净化的提交输入，
  通过现有消息 ID 去重将其合入重新加载的状态。([#6800])

- **沙箱：** AIO 拆除失败后保留绑定代际的元数据与隔离围栏，确认运行时资源已不存在
  后才退役记录，并保留失败的关闭目标以供重试，不再误报销毁成功。其他资源仍会被
  尝试清理。([#7001])

- **流式传输：** 在条件锁下退役 Memory 流代际，释放保留的载荷，并以重放缺口信号
  唤醒尚未读完的消费者。清理不再让订阅者滞留于脱离注册表的缓冲区，也不会让其跟随
  新创建的代际。([#6992])

- **运行时：** 为强制关闭时的 RunJournal 进度快照与事件写入设置有界收尾。不响应
  取消的持久化仍受监督，不再无限阻塞资源释放或关闭；正常刷新保留持久性语义。
  ([#6990])

- **技能：** 不同事件循环上的并发 `skill_manage` 调用现在可以正确唤醒并串行执行，
  避免同步客户端与 TUI 卡住。等待不占用执行器线程，被取消的等待者也不遗留所有权。
  ([#7020])

- **流式传输：** 订阅前校验数值重连游标，包括整数转换失败及 Redis 的 ASCII 无符号
  64 位分量。超大或无效值按格式错误游标策略处理，不再终止订阅。([#6690])

- **MCP：** 派发前消费已经解决或缺失的持久任务通知快照，避免跟踪状况恢复后仍启动
  空通知运行，或持续重试空事件直到进入死信状态。([#6693])

- **沙箱：** 写入本地文件或 shell 命令时，转换冒号连接的虚拟路径列表中的每一项，
  保留可用的 PATH、PYTHONPATH 与自定义挂载列表，不再仅转换第一项。([#7002])

- **脚本：** 检测可选依赖与允许本地启动时，在显式的 `DEER_FLOW_CONFIG_PATH`
  之后优先使用 `DEER_FLOW_PROJECT_ROOT/config.yaml`。外部项目配置不再丢失必需
  extras，也不因检出目录缺少自身配置而失败。([#6934])

- **GitHub 研究：** 对 Contents API 请求中的原始仓库相对文件路径编码一次，在两种
  HTTP 后端中都保留目录分隔符、百分号、查询/片段字符、空格及 Unicode。([#7018])

- **上传：** 所有大小的源文件都在线程中转换文档，不再按压缩大小分流，避免体积小但
  解析昂贵的文件阻塞事件循环。转换仍需显式启用，取消仍等待工作线程完成清理。
  ([#6924])

- **沙箱：** 退役已不存在的代际时保留并发写入的隔离围栏。目录刚变为非空不再中断
  拆除，也不会移除其他 worker 的保护。([#6961])

- **TUI：** 桥接期限到达时请求取消尚未完成的持久化工作，避免已放弃的标题更新继续
  无限制运行。取消仍是协作式的，不会撤销已提交的写入。([#6927])

- **infoquest：** 校验搜索响应信封与结果容器，将格式错误的 HTTP-200 载荷报告为
  格式错误，不再返回 Python 异常或看似成功的空搜索。([#6932])

- **MCP：** 改写本地文件结果时原样保留远程 URL 字节，包括带签名的查询字符串与
  片段。真正的本地路径和 `file:` 引用仍按现有线程根目录检查进行转换。([#6878])

- **智能体：** 模型目录正在加载、不可用或未包含实际模型时，保留已保存的思考与推理
  默认值，避免无关设置编辑静默清除这些覆盖项。([#6907])

- **验收：** 识别完整的原生 Node TAP/spec 汇总，要求至少一次实际通过，失败与取消
  优先。空运行、全部跳过、全部 todo 及不完整记录仍保持未验证，包括带颜色的 Node
  24 输出。([#6953])

- **流式传输：** 已观察到的 Redis 流消失时发出重放缺口信号，让 SSE 重新加载持久
  状态，不再无限发送心跳。`/wait` 在判断运行完成前刷新已持久化的状态。([#6951])

- **Docker：** 两种启动器一致处理省略、空白、空引号和 YAML null 的 AIO provisioner
  URL，选择本地 AIO 及其 socket overlay，不再错误启动 Kubernetes provisioner。
  ([#6945])

- **前端：** 识别抓取内容中一级 Markdown 标题之后的制表符，显示文档标题而不是
  回退到 URL。保留现有缩进与标题级别限制。([#6923])

- **客户端：** 按消息累积流式令牌用量增量，并与完成快照对账，避免重复计数。终态
  用量和 TUI 现在与 Gemini/vLLM 的纯用量 chunk 及输入令牌修正保持一致。([#6939])

- **摘要：** 压缩替换历史前，按从旧到新的顺序分块处理全部选定历史，包括超长消息
  中连续的片段。只允许缩短生成的摘要承接内容；分块失败、预算无法满足或达到 64 块
  上限时，原历史保持完整。([#6918])

- **harness：** 对 Responses API 的 `incomplete`/`max_output_tokens` 终止应用长度
  上限策略，包括 SSE。保留文本与推理，抑制已解析和原生工具调用块，防止被截断的
  调用执行，或在没有工具输出时重放。([#6946])

- **验收：** 详细 Go 测试记录中没有通过用例且全部跳过时，保持未验证，不再把 `PASS`
  和包级 `ok` 横幅当作测试实际通过的证据。([#6957])

- **压缩：** 原始检查点包含待执行任务或无法检查时，以 HTTP 409 拒绝手动压缩。
  暂停的工具派发保留其执行位置，不会因新检查点而丢失。([#6929])

- **E2B：** 将字面 grep 模式原样传给 `grep -F`，避免额外反斜杠让标点和空格产生
  假阴性。正则模式仍按现有方式校验。([#6952])

- **运行时：** 将宿主取消延后至所有终态收尾阶段完成，包括回执/状态持久化、完成
  钩子、扩展通知及流 END。所需终态尾部处理结束后，再传播取消。([#6914])

- **运行时：** 将 SQLAlchemy 风格的 PostgreSQL DSN 传给同步检查点存储及同步/异步
  Store 前先归一化，即使未配置自定义 schema，也会剥离 `+driver` 后缀。([#6917])

- **验收：** 要求完整的 unittest 计数与成功汇总，且至少一个普通测试通过。全部跳过、
  全部为预期失败的套件和单独的 `OK` 横幅，不再满足 `tests_passed` 条件。([#6916])

- **搜索：** 将 DuckDuckGo 依赖、传输及提供方失败上报为错误，不再返回
  `No results found`，让智能体区分服务故障与合法的空查询结果。([#6648])

- **社区工具：** 发布前预留 Browserless 截图输出名称，避免并发或同秒截图选中同一个
  空闲文件名后静默互相覆盖。([#6901])

- **子智能体：** 在初始化、执行和验收期间持续续期持久批次租约，并用每次认领的
  所有权代际约束确认。原子变更阻止过期 SQLite worker 或恢复扫描覆盖较新的尝试。
  ([#6764])

- **运行时：** 调用者取消后，已接纳的事件写入仍由 RunJournal 持有。隔离无法确定的
  提交结果，不重试可能已提交的批次，也不让后续事件超越它，避免事件丢失和重复重放。
  ([#6846])

- **serper：** 非空网页或图片结果容器中没有可用对象时，报告响应格式错误，不再声称
  查询无结果。缺失或确实为空的列表仍视为空。([#6779])

- **OpenSandbox：** 对明确的命令期限到达结果报告 `Exit Code: 124`，同时保留部分
  stdout 与 stderr。其他缺失退出码、仅含信号的状态及传输失败保留现有报告方式。
  ([#6885])

- **沙箱：** 缩短隔离路径中的哈希分量，避免深层 home 与临时目录触发 Windows
  `MAX_PATH` 失败。([#6880])

- **上传：** 跳过格式错误的文件名与预期的逐文件探测失败，并安全格式化超大字节数，
  避免无效附件元数据中止轮次或遮蔽同批有效上传。([#6882])

- **客户端：** 对账首个状态快照之前追加的文本，只发出超出已流式发送消息的后缀。
  中间件追加内容现在可以到达嵌入式 `chat()` 调用者，不重复文本、元数据或工具调用。
  ([#6910])

- **运行时：** 数据库写入前将传入的运行事件时间戳归一化为 UTC，让 SQLite 丢弃
  时区偏移后仍表示同一时刻。不重写已有时间戳。([#6894])

- **制品：** 为隔离的 HTML 预览提供经过认证的静态资源字节，恢复同目录图片、
  样式表、CSS 导入与经典脚本，无需授予 iframe 同源访问。([#6701])

- **模型：** 在绑定和直接调用中保留 Codex 的 `tool_choice`，HTTP 派发前依据可用
  函数工具校验强制选择。无工具时仍可使用有效的 `auto` 和 `none`。([#6898])

- **模型：** 默认将 `gpt-6` 系列 ChatOpenAI 模型路由到 Responses API，并使用
  `responses/v1` 输出，恢复固定版本适配器的工具调用能力。运维显式设置的 API/输出
  选项仍优先。([#6863])

- **知识：** 将 RAGFlow 原生引用清理限制在其自身命名空间，使混合委派结果中的统一
  `#knowledge-source-...` 链接及证据在工具输出预算处理后仍然保留。([#6886])

- **Slack：** 接受用户 `file_share` 事件及纯文件消息，通过现有入站文件流程下载
  私有附件。其他消息子类型与机器人消息仍被排除。([#6855])

- **验收：** 识别执行过测试的完整成功 Cargo 目标汇总，空的同级目标不再否决已通过
  的目标。单独成功横幅、全部为空或全部忽略的运行仍保持未验证。([#6891])

- **serply：** 非空结果容器没有可用对象时视为格式错误，不再报告无搜索结果。
  缺失或确实为空的容器保持当前行为。([#6796])

- **Discord：** 接受纯文件入站消息、提取附件描述，并通过共享摄取流程有界下载 CDN
  字节，保留提及与线程门禁。([#6857])

- **MCP：** 会话池承压时仅淘汰空闲属主，按属主身份跟踪普通工具与持久任务的活跃
  调用。所有会话都忙时拒绝新的获取或提升，不中断已经接纳的调用。([#6900])

- **智能体：** 将标准顶层文件/图片 URL 内容块捕获为持久制品句柄，保留旧版
  `source.url` 支持，并从同一种表示中提取 URL 与 MIME 元数据。([#6893])

- **前端：** 跨夏令时边界显示已保存的一次性任务时，应用调度器对缺失/重复本地时间
  的策略。新的缺失时间输入仍无效，仅修改标题时保留已保存时刻。([#6756])

- **子智能体：** 测试验收要求完整的 Maven 或 Gradle 运行器计数，且至少一个测试未
  被跳过。构建成功横幅、跳过的任务与不完整计数不再证明测试通过；已报告失败优先。
  ([#6868])

- **记忆：** 在现有获取锁期限内，重试打开作用域锁文件时的 Windows 瞬时失败，避免
  并发调用首次创建文件时出错。([#6870])

- **脚本：** 通过 stdin 而非多行 argv 传入配置升级 Python 程序，避免 Windows shim
  重新解析失败。解析器探测会在 AppConfig 之前显式加载所选环境文件。([#6845])

- **tencent-wsa：** 非空 `Pages` 中没有可用页面对象时报告格式错误，保留格式错误
  响应与合法空搜索之间的区别。([#6799])

- **沙箱：** 为 E2B 与 BoxLite 的 bash 期限错误追加 `Exit Code: 124`，向模型与
  验收检查器提供与其他提供方一致的显式超时标记。([#6848])

- **Telegram：** 运行期间缓存的回复目标被删除后，允许继续在私聊发送新回复与附件。
  工作确认和流式预览采用同一策略；群回复仍保持严格检查以保留论坛路由。([#6791])

- **图片查看：** 每次模型请求重新注入的上下文上限为 4 张图片和 28 MiB base64 数据，
  优先纳入近期图片并跳过超预算读取。轻量元数据和省略提示让智能体可以重新查看较早
  图片，无需再次发送线程的全部图片历史。([#6828], [#6829])

- **沙箱：** 将新创建的 E2B 沙箱提供给工具前，恢复已持久化的属主/线程 workspace、
  uploads、outputs 与 ACP 文件。活跃及暖池客户端保留实时内容；恢复失败或超预算
  时获取失败，并清理尚未完成初始化的虚拟机。([#6824])

- **MindIE：** XML 历史重放中遇到无法序列化的工具参数时，回退到字符串渲染，避免
  Python set 或循环载荷导致线程中后续每次请求都失败。([#6839])

- **前端：** 在 Markdown 面板与独立查看器中，通过当前线程制品端点解析本地及文档
  相对图片。文件或线程上下文变化时刷新目标，保留外部 URL 与现有净化逻辑。([#6827])

- **沙箱：** 将 AIO 格式错误的文件缺失响应报告为可操作的
  `file not found or unreadable` 错误，不再暴露 SDK 校验细节并诱导反复读取不存在的
  文件。([#6834])

- **模型：** 旧版关闭思考模板容忍显式 null 键，避免原本可接受的 YAML 配置在模型
  构建时产生属性错误。([#6838])

- **上传：** 即使 NTFS 的硬链接计数过期，也允许 Windows 替换上传，并通过 inode
  身份识别已发布的暂存别名。首次认领上传与 POSIX 多链接检查仍保留严格保护。
  ([#6821])

- **认证：** 追加登录参数时保留 OIDC 授权端点已有的编码值、空值和重复查询参数，
  同时覆盖发现端点与显式配置覆盖。([#6831])

- **Buzz：** 将标量 `allowed_users` 公钥解析为一个成员，通过共享允许列表辅助函数
  校验条目，不再逐字符迭代或因格式错误标量崩溃。空配置仍拒绝所有用户。([#6811])

- **技能：** 要求 front matter 的 `---` 分隔符占据完整一行，仅允许末尾空格/制表符。
  保留结束分隔符之后指令正文的空行与缩进。([#6817])

- **沙箱：** 向非本地命令执行转发 `sandbox.bash_command_timeout`，不再静默使用
  远程提供方的默认值。([#6782])

- **沙箱：** 用单调时钟测量同步 AIO 就绪期限，防止系统时钟校正延长等待，或在沙箱
  就绪前过早结束等待。([#6823])

- **Telegram：** 通过共享清理属主排空被中断的启动工作，仅停止正在运行的 SDK 组件，
  并在轮询循环退出前关闭部分初始化的 Bot HTTP 客户端。取消与超时后仍可重试清理。
  ([#6810])

- **微信：** 二维码状态请求改用专门的 30 秒超时，不再使用通用的 10 秒超时，并保留
  调用者显式覆盖。([#6783])

- **扩展：** Agent Teams 结果游标锚点通过哈希生成，不再依赖任务 ID 格式；将已取消
  请求投影为不可用答案，不作为可搜索的成功结果。取消通知仍保留在历史中。([#6832])

- **智能体：** 用单调时钟测量 LLM 熔断器恢复窗口，避免系统时钟变化延长或过早结束
  快速失败期。绝对 HTTP 日期的重试计算仍使用系统时钟。([#6806])

- **循环检测：** 警告级别的智能体可在最终回答前使用文件写入工具保存已收集结果。
  警告针对重复调用，不再禁止所有工具；阈值与硬停止保持不变。([#6804])

- **LLM：** 对未产生任何 generation chunk 的流式 HTTP-200 响应，通过现有瞬时错误
  退避与预算重试，与非流式空生成情况一致。其他 `ValueError` 仍归为通用错误。
  ([#6803])

- **Slack：** 关闭期间继续持有执行器中的连接工作，等待其结束后才在事件循环之外
  关闭 Socket Mode 客户端。超时或取消的 stop 保留清理所有权以供重试，不再允许
  晚到的连接重新打开 socket。([#6808])

- **制品：** 在应用会话期间，按账号、对话和路径保留未保存的制品草稿。切换到其他
  线程或工作区页面再返回，不再静默丢弃编辑内容。([#6700])

- **Buzz：** `mention_free_channels` 接受单个 ID 或列表，避免标量字符串被拆成字符，
  或数字标量导致连接器初始化崩溃。空白值仍不授予豁免。([#6776])

- **浏览器：** 通过临时文件和原子发布写入截图及 Browserless 截图/抓取输出，避免
  写入失败后在最终制品名称下留下残缺截图。([#6731])

- **运行时：** 按规范任务顺序重建缓存的增量历史通道写入，同时保留每个任务内部的
  写入序列。并行分支步骤之后，Memory 检查点历史不再因缓存冷热而变化。([#6774])

- **Telegram：** 有界停止与调用者取消期间保留单个轮询循环清理操作。重试停止会
  等待同一属主，不再取消清理、提前关闭循环或与另一轮拆除竞争。([#6772])

- **前端：** 在输入框中插入引用后立即将光标放到其后，避免即时输入出现在引用之前，
  或晚到的动画帧回调覆盖用户移动的光标位置。([#6762])

- **扩展：** 按团队隔离 Agent Teams 执行/控制锁和后台 worker，慢宿主调用不占用
  调度锁。按属主轮转接纳尝试，派发前预留槽位，使无关团队保持响应，新工作获得
  公平访问。([#6754])

- **记忆：** 子串回退搜索读取完整事实范围，不再仅搜索默认第一页的 100 条；禁用
  索引检索时，后续页面中的匹配事实也可被发现。([#6732])

- **记忆：** 保留自由定义的事实类别，不再把非核心标签改写为 `other`，恢复对
  `personal` 及抽取出的 `knowledge` 等标签的精确类别搜索与回读。([#6733])

- **OpenSandbox：** 暖池停放前，将线程中的常规输出文件镜像到属主的本地制品目录，
  使已呈现的报告可通过 Gateway 下载，不再对仅存于远程的文件返回 404。([#6699])

- **沙箱：** 对 PowerShell 下原生子进程输出使用宿主区域设置编码回退，在 Windows
  代码页上保留非 ASCII 工具结果，同时保持有效 UTF-8 输出不变。([#6727])

- **sofya：** 非空结果列表没有可用对象时报告格式错误，不再把格式错误的搜索/抓取
  响应视为无结果。([#6719])

- **钉钉：** Markdown 回退表格只在未转义的竖线处分列，每侧至多移除一个外边框
  单元格。转义分隔符与边缘空单元格不再使值偏移到错误标签之下。([#6741])

- **前端：** 切换到 Custom cron 时保留当前预设周期，包括星期与月内日期；后续修改
  预设后也反映新设置，不再恢复过期的自定义表达式。([#6749])

- **智能体：** 保留旧文件用于回退时，仍允许更新 SQL 存储中的自定义智能体。仅对
  文件存储应用旧布局保护，保持 HTTP 与工具更新一致。([#6747])

- **记忆：** 线程的下一轮落到另一个 Gateway 实例上或进程重启后，DeerMem 不再把已经
  抽取过的对话轮次再次交给记忆 LLM。抽取水位（每个线程已抽取到的最后一条消息）此前只
  存在进程内缓存中；现在还会写入共享 `storage_path` 下的
  `users/{user}/agents/{agent}/.metadata/watermarks.json`（条目数受 `watermark_max_keys`
  约束，不改变记忆 revision），每次更新从进程内副本与持久化副本中更靠后的那一个之后开始。
  清空记忆时，该文件与该 agent 的其他 `.metadata` sidecar 一并删除。没有 id 的消息以其
  文本的 SHA-256 摘要识别，sidecar 中不保存对话文本。
  (issue #7204, [#7205])

- **技能：** `GET /api/skills/custom/{skill_name}/history` 收到非法技能名（不是
  hyphen-case，或超过 64 个字符）时，现在与删除、回滚一样返回 `400`，不再返回 `500`
  并在每次请求时记录一次带堆栈的错误日志。只有名称校验映射为 `400`：损坏的历史文件
  （JSON 格式错误或非 UTF-8）仍返回 `500`，此前对其返回 `400` 的
  `POST .../rollback` 现在也返回 `500`。用非法名称删除技能时不再记录变更尾部
  （mutation tail）错误日志。 ([#7123])

- **渠道：** 同一条 IM 消息被投递两次不再被执行两次，两个 Gateway 实例也不再把一个新
  会话拆到两个线程上。Discord 私信此前没有入站去重键（没有 guild id），而 Discord 线程
  内的回复在不跟踪该线程的实例上会得到另一个键；由于每个实例的会话都会收到每条消息，
  两个实例都会作答。Discord 消息现在按 guild（私信记为 `dm`）和消息所在频道生成去重键，
  适配器在创建 Discord 线程之前先认领该键，因此只有一个实例会创建线程。超过 10 分钟
  去重窗口、重启之后或共享去重存储不可用时，重投递此前会启动第二次运行（GitHub 的
  “Redeliver”可能发出重复评论）。现在带去重键的消息发起的每个 IM 运行请求都携带由去重键
  派生的 `Idempotency-Key`，人类消息 id 也由同一个键派生，因此 Gateway 会返回首次投递
  时已接纳的运行：重投递会重放其事件流、从线程状态读取这条消息对应的轮次，或回复“该消息
  仍在处理中”，而不会把这一轮再执行一遍——即使首次运行失败，或 `/new` 之后会话已换到新
  线程也是如此：Gateway 对受信内部调用方的 `Idempotency-Key` 只按 owner 而不再按 owner 与
  线程划分作用域，在另一个线程上复用已用过的 key 现在返回 `409` 而不是 `500`。
  两个实例为同一会话的第一条消息各自创建线程时，绑定现在以“不存在才插入”的方式在
  `channel_conversations` / `channel_thread_bindings` 中认领：落败的实例改用胜出者的线程
  并删除自己创建的空线程，`/new` 仍会重新绑定到新线程。 (issue #7103, [#7104])

- **技能：** agent 通过 `skill_manage` 工具创建、编辑、修补或删除的技能，现在会像通过
  技能 API 所做的修改一样，传达到共享同一 home 卷的每个 Gateway 进程。此前该工具只刷新
  本进程的技能提示缓存，对端副本会继续为该用户渲染旧的技能列表；现在它在本地刷新之后、
  于事件循环之外发布同一个按用户限定的共享缓存重置标记。写入、历史记录、刷新与标记作为
  一个整体完成，因此写入途中被取消的运行不再让本进程或对端继续使用过期列表。标记无法写入
  时，工具会报告修改已生效但未能通知其他进程，而不会让人误以为写入失败。 ([#7099])

- **provisioner：** 两个 provisioner 副本在 `K8S_NAMESPACE` 尚不存在时同时启动，输掉
  创建竞争的一方不再在启动时崩溃：它收到的 `409 AlreadyExists` 现在视为命名空间已存在，
  与 Pod 和 Service 的创建一致。Helm 部署中 provisioner 运行在其管理的命名空间内，从不
  经过这条路径。 ([#7099])

- **项目：** 向调用者无权写入的项目上传书架文档或从对话保存文件时，不再遗留目录，
  也不再返回 `500`。这两个路由此前先把请求体暂存到
  `users/{user_id}/projects/{project_id}/` 下才检查项目，因此不存在、属于他人或已归档
  的 id 会留下一个回收站对账永远不会清理的空 `{project_id}/documents/` 目录，而超过单个
  路径分量长度的 id 会因 `ENAMETOOLONG` 失败。现在会先确认项目归调用者所有且处于活跃
  状态，不写任何内容即返回同样的 `404`；书架插入仍会在项目行锁下再次检查。 ([#7040])

- **skills：** 在尚无 `extensions_config.json` 时切换技能开关，现在会在项目根目录
  （`DEER_FLOW_PROJECT_ROOT`，未设置时为工作目录）创建该文件，这与 MCP 编辑器已有的
  创建位置一致，也是配置解析最先查找的位置。此前技能开关使用工作目录的父目录：当
  Gateway 不是从 `backend/` 启动时，新文件会落在查找路径之外，重新加载后开关被静默
  丢弃，之后的 MCP 编辑还会再创建第二个文件。现在两个路由共用
  `ExtensionsConfig.default_config_path()`。Docker 与 `make dev` 不受影响：它们设置了
  配置路径，或者项目根目录恰好就是那个父目录。 ([#7048])

- **工作流：** 脚本工作流等待耗时较长的子 Agent 运行时，不再无视 `timeout_seconds`，
  在约 209 秒后因 `Worker turn limit` 失败。此前只要步骤尚未完成，监督器就会在每次
  20 ms 轮询时向 QuickJS worker 重发一个空帧，每次往返都会计入 10,000 次交互上限。
  现在 worker 会报告其作业队列何时已排空，随后监督器在本地等待尚未完成的调用，不再
  交换帧（仍每隔 20 ms 检查取消、故障和 worker 退出），因此空闲等待不再消耗交互次数，
  `timeout_seconds` 成为唯一的实际耗时上限；持续驱动作业队列的脚本仍受交互次数上限
  约束。(issue [#7022], [#7024])

- **浏览器：** `browser_screenshot` 不再替换线程 outputs 目录中已存在的文件。此前以
  `report.png` 保存的截图会覆盖用户自己的 `report.png`、更早的截图，或同一秒内生成的
  另一张默认命名截图；现在会像 `web_capture` 一样改用下一个空闲名称（`report-1.png`、
  `report-2.png`……），工具结果会报告实际使用的名称。完整截图通过硬链接发布到目标名称，
  因此并发占用的名称会被跳过而不是被替换，最终名称也不会暴露写了一半的文件。与 Gateway
  上传相同，outputs 目录需要支持硬链接；不支持时工具会报错，而不会覆盖已有文件。发布前
  被替换的暂存截图（例如换成指向宿主机文件的符号链接）绝不会被链接到 outputs，工具会
  报错。 ([#6913])

- **llm：** 流式响应已返回 `200` 之后才在流内报告的 provider 错误，现在会像以 HTTP
  状态码返回的同一错误一样重试。为了用 SSE keepalive 维持慢请求而提前返回 `200` 的
  OpenAI 兼容网关，会把之后发生的 504 作为 SSE `error` 事件发出；openai SDK 将其抛出为
  不带状态码的 `APIError`，因此 `LLMErrorHandlingMiddleware` 此前把它归为普通错误，
  运行在第一次尝试后即失败。现在这类不带状态码的错误会依次从数字型 `code` 或 `status`
  字段、消息中明确写出的 `[504]`、`HTTP 502` 或 `status 503`（`messages[502]` 这类
  数组下标不算）、以及 `type: server_error`（视为 500）中取得 4xx 或 5xx 状态码；都
  取不到时，繁忙判断才会额外匹配 `rate-limit`、`RATE_LIMIT_…` 等写法。重试预算、退避
  和熔断器按对应的 HTTP 错误处理；带状态码的错误分类不变。 (issue #6896, [#6897])

- **渠道：** 从 IM 渠道发起的运行不再随接收消息的 Gateway 实例一起消亡。manager 在整个
  运行期间保持 `runs.wait` / `runs.stream` 请求打开，而 Gateway 会在创建请求断开时取消
  运行，除非该请求声明了 `on_disconnect: continue`；因此 leader 切换、滚动重启或接收
  实例崩溃都会取消所有进行中的 IM 运行。渠道运行现在声明 `continue`，运行会在执行它的
  Gateway 上完成并持久化对话线程状态——即使 IM 回复随旧传输丢失，答案仍可在 Web UI
  中查看。同一策略也覆盖 Slack/Discord `runs.wait` 遇到 SDK 300 秒读超时的情况：聊天里
  仍会收到错误回复，但运行会在后台完成而不再被取消。由于运行会继续，manager 现在在运行
  请求发出之后保留入站去重键（worker 被取消、读超时、连接断开）：provider 在新持有者上的
  重投递会被丢弃，而不是把这一轮再执行一遍；Gateway 拒绝的请求或发送前的失败仍会释放该键
  以便重试。即发即弃渠道（GitHub）不受影响：`runs.create` 在运行进入 pending 后即返回。
  ([#6876])

- **部署：** Gateway 容器现在可以优雅关闭。生产 compose 的 `command`、
  `backend/Dockerfile` 中的两个 `CMD` 以及 Helm chart 此前都通过
  `sh -c "cd backend && … uv run … uvicorn …"` 启动服务，导致没有 SIGTERM 处理器的
  `sh` 成为 PID 1，内核因而丢弃停止信号：uvicorn 从不关闭，lifespan 收尾流程
  （记忆队列刷新、运行排空、渠道、调度器和 MCP 关闭）也从不执行，每次停止都会耗尽
  宽限期，最终以 SIGKILL（退出码 137）结束。现在所有生产启动路径都像已有的
  `docker/dev-entrypoint.sh` 一样通过 `exec` 执行服务器，compose 的 gateway 也设置了
  `init: true`，确保孤立的孙进程仍能被回收。(issue #6835, [#6836])

- **渠道：** `FeishuChannel.stop()` 和 `DingTalkChannel.stop()` 现在会结束各自的
  SDK 线程，不再超时。两个 SDK 都在仅于致命错误时才会退出的线程私有事件循环上运行，
  因此此前每次停止都会等待线程 5 秒、抛出 `ChannelStopTimeout`，并让旧进程的平台连接
  继续存活；重启、重新部署以及即将引入的按 provider 划分的 leader 交接都无法释放连接。
  现在各渠道在锁保护下公开该循环，`stop()` 在其上安排关闭操作，再等待线程结束。
  飞书在关闭 socket 和停止循环前禁用 lark-oapi 的 `_auto_reconnect`，因为 SDK 的
  `start()` 否则会在重连分支中吞掉循环被中断的异常并再次连接；钉钉自行驱动一份
  dingtalk-stream 连接循环（SDK 的循环是 `while True`，还会捕获 `CancelledError`），
  每次连接前重新检查运行标志，并自行通过带超时限制的 `httpx` 发送 ticket 请求
  （SDK 的 `requests.post` 没有超时，端点卡住就可能阻塞线程或进程退出），日志也只
  记录端点，不再记录携带 ticket 的连接载荷。对端一直不回应关闭帧时，两个渠道都会
  主动中止传输，而不再把 socket 留给垃圾回收，因为有界的关闭等待会取消 websockets
  自身的关闭超时中止逻辑。共享的 `shutdown_private_loop` 会取消 SDK 遗留的任务、
  在限定时间内排空并关闭循环；客户端创建前收到停止请求时不会发起连接。
  `ChannelStopTimeout` 现在仅用于线程确实卡在 SDK 调用中的情形。Telegram 原本就
  以这种方式停止循环，行为不变。([#6798])

- **前端：** 用户管理设置页不再在静态网站演示中发出注定失败的查询，非管理员的
  `?settings=users` 深链接也不再打开仅管理员可见的面板。该页面此前只以
  `system_role === "admin"` 判断，而演示用户名义上是管理员，静态响应层又没有
  `/api/v1/admin/users` 路由，因此演示中出现了加载失败横幅；现在它同时以
  `isStaticWebsiteOnly()` 判断，与模型设置页的先例一致，用户页的 `adminOnly` 文案也
  补上了模型文案已有的“演示中不可用”一句话。深链接此前对照一个无条件包含 `users`
  的分区映射做校验，因此非管理员的深链接会落在一个其导航并不提供的分区上；现在对话框
  从实际呈现给当前用户的导航推导激活分区，并回退到第一个可用分区。([#6691])

- **目标：** 外部 state 和运行输入写入现在会在写状态或受理运行之前，以 400 拒绝缺失、
  非字符串、空白或超限的目标文本，历史 checkpoint 重放沿用当前目标而不再复活旧目标。
  此前一次 state 写入可以存储没有目标的 `{status: "active"}`——前端会隐藏这个目标，
  但后端锁定编辑、其评估器也会失败——而重新生成回答会恢复用户此后已清除或已完成的
  目标，连同其已用的续跑预算一并恢复。存在的计数/上限字段必须是非负整数，保留的
  reducer Overwrite 标记会被拒绝，重放会丢弃旧回答的 `goal_outcome`，使其无法为替换后
  的回答背书。([#6685])

- **lark：** Lark CLI 的技能文件与安装清单现在以原子方式发布，不再使用截断式写入。
  `_write_skill_file` 和 `_write_manifest` 此前直接写最终路径，写入中途崩溃会留下无法
  解析的残缺技能文件——或一份写了一半的清单，而清单的 `content_sha256` 正是安装校验
  所依据的值，因此既无法修复也无法重新校验。两处调用点现在都改走模块内已有的
  `_publish_bytes_atomically` 辅助函数。([#6683])

- **运行时：** 跨 worker 的取消接管现在会给运行标记 `stop_reason="orphan_recovered"`，
  使仅从存储读取的 SSE 和 `wait` 消费者能看到运行结束。此前当取消请求落在不拥有该运行
  的 worker 上、而该运行的租约已超过宽限窗口过期时，`RunManager.cancel()` 会接管运行
  并将其持久标记为 `error`，但让 `stop_reason` 留空；消费者仅存的存活信号——
  `_orphan_recovery_observed_after_heartbeat()` 中的心跳回退——在合成 END 之前需要该
  标记，因此订阅者一直在心跳上循环，等待一个再没有存活 worker 会发布的 END。接管认领
  现在传入 `stop_reason=ORPHAN_RECOVERY_STOP_REASON`，与周期性孤儿恢复保持一致；
  API、配置和线上格式均无变化。([#6674])

- **记忆：** DeerMem 的抽取防抖现在按对话分别计时，安静的对话不再被繁忙的对话饿死。
  此前队列级防抖计时器会被每条被受理的普通更新重置，因此当另一个对话以快于
  `debounce_seconds` 的频率提交更新时，一条更新会无限期等待，对同一个键的持续刷新可能
  让抽取被无限推迟。防抖现在按 `(thread_id, user_id, agent_name)` 独立运行，使用单调
  递增的 `first_at`/`due_at` 时间，新增的 `memory.backend_config.max_wait_seconds`
  （默认 300）把就绪时间限制在 `min(last_arrival + debounce, first_arrival +
  max_wait)`。仍然只有一个计时器和一个串行消费者；紧急快照仍然立即就绪，显式的
  `flush`、`flush_nowait` 和关机时的 `flush_sync` 也会排空尚未到期的条目。([#6672])

- **lark：** 解包出的 `lark-cli` 运行时二进制和沙箱启动器现在通过临时文件加
  `os.replace` 发布，而不是先截断式打开再 `chmod 0o755`，写入中途崩溃不会再留下可执行
  残片——对解包的运行时来说是一个很大的残片。发布失败时保留原有二进制，也不会留下
  临时文件。([#6671])

- **工具：** 默认智能体的全局 `SOUL.md` 现在通过先写临时文件再 `os.replace` 的方式
  发布，`setup_agent` 被中断后不再留下被截断的人设文件。此前写入使用截断式的
  `write_text`，会在新内容落地之前先破坏原文件；由于提示词构建器每次运行都会把
  `SOUL.md` 追加到系统提示词中，智能体随后会在人格和指令部分缺失的情况下无声运行。
  自定义智能体的持久化早已是原子的——这是该文件最后一处可能被撕裂的写入。([#6668])

- **智能体：** `type` 不是字符串的内容块现在会被跳过，而不是让整个运行崩溃。
  `model_response.has_visible_content` 和 `ParentContextSnapshot.from_state` 此前用
  集合成员测试探测块类型，因此提供方发出的 `type: []` 或 `type: {}`——合法
  JSON——会让 `TypeError: unhashable type` 从调用中抛出：`has_visible_content` 经由
  llm-error-handling、terminal-response 和 model-length 中间件在每个模型响应上运行，
  把本已完成的响应变成一次失败的运行，而该快照是每次后台子智能体派发的种子。两处探测
  现在改用相等（元组）成员测试，`_MEDIA_BLOCK_TYPES` 也改成了元组；格式良好的块的分类
  结果与之前完全一致。([#6664])

- **前端：** SSE 重放缺口恢复不再覆盖较新运行的重连指针。恢复期间客户端会清除匹配的
  `lg:stream:<thread>` 键并等待持久化的线程状态；读取未决时另一个运行可能认领该键，
  而恢复随后会把旧运行 ID 无条件写回，因此之后查找标签页本地的重连元数据会选中旧运行，
  而不是最近认领该指针的运行。现在只有当槽位为空或仍指向正在恢复的运行时才恢复恢复
  元数据；初始恢复和加入式恢复仍照常恢复各自的指针，正在恢复的流也保留其保留尾部的
  `Last-Event-ID`。([#6662])

- **技能：** 内置 GitHub 研究技能的无依赖 urllib 回退现在用标准库 `urlencode` 编码
  查询参数。此前它把查询值直接拼接进 URL，因此仓库限定词中包含空格时搜索会以
  `InvalidURL` 失败，带空格的标签过滤器同样失败，保留字符还可能改变查询或变成片段。
  离线回归覆盖含空格、Unicode、加号、与号和片段标记的搜索、标签过滤器以及普通分页。
  ([#6661])

- **acp：** `invoke_acp_agent` 现在能启动 `command` 为不带扩展名的 Windows 绝对路径
  的 ACP 智能体——这是 npm 全局 shim 的标准布局，`...\npm\mcode` 与
  `mcode.cmd` 并排存在。SDK 用 `asyncio.create_subprocess_exec` 派生进程，不做
  `PATHEXT` 查找，因此无扩展名的 shell 脚本以 `WinError 193` 失败（当只存在 `.cmd`
  时则是 `FileNotFoundError`），而 #6598 的分隔符防护——对相对命令必不可少，因为其
  含义取决于派生时的 cwd——也错误地吞掉了绝对路径。`_resolve_agent_command` 现在把
  裸名称和绝对路径都交给 `shutil.which`（它会在命令自身所在目录探测 `PATHEXT`），只对
  相对路径短路处理；没有匹配时返回配置的原始值，使“未找到”补救提示仍能指出操作者写
  的值。查找结果本身已是绝对路径时原样返回，因此符号链接后的 `..` 不再被按字面折叠。
  ([#6656])

- **tavily：** Tavily 的 `web_search` 和 `web_fetch` 工具现在先校验 HTTP 成功载荷再
  做归一化，返回提供方结构化的格式错误而不是原始异常。此前工具直接读取 SDK 解码后的
  响应体而不检查其形状，因此一个 `200` 但并非文档所述结果对象图的响应体——
  `results: null`、字典形状的 `results`、缺少 `title`/`url`/`content` 的条目、非字符串
  的 `raw_content`——会以 `TypeError`/`KeyError`/`AttributeError` 连同堆栈跟踪逃出
  工具边界，没有任何可行动的信号，而 brave、serper、serply、sofya、tencent_wsa、
  unbrowse 和 groundroute 早已应用了相应的包容规则。非对象条目按顺序跳过，缺少叶子
  字段的对象条目归一化为空文本，`results` 缺失或为空时保持现有行为，`raw_content` 在
  4096 字符截断之前先转为文本，格式错误只记录畸形容器的名称和类型——绝不记录查询、
  URL、凭据或载荷值。([#6645])

- **运行时：** `RunManager.shutdown()` 现在也会排空终态已暂存但尚未提交的运行，因此
  `make stop`、pod 滚动更新或收尾期间的 SIGINT 不再破坏运行的收尾部分。此前排空只选取
  `pending`/`running` 记录，但使用事件存储时运行会先在内存中暂存终态
  （`terminal_commit_pending=True`），然后继续收尾——日志刷盘、投递回执、工作区扫描、
  时长写入、延迟的终态提交——同时对外已读作 `success`/`error`，因此 shutdown 不等待它
  就返回，checkpointer 可能在时长写入落地前关闭，这正是排空机制要防止的那类
  `PoolClosed` 竞态。这些运行会被等待而不是被取消（取消会跳过终态收尾）；只有真正活跃
  的记录才像以前一样被取消，而在排空预算内未能落定的暂存终态运行保留其暂存状态，不会被
  改写成 `interrupted`。([#6620])

- **lark：** Lark CLI 的 shim、启动器和运行时标记现在以原子方式发布，不再使用截断式
  打开。`install_shim()` 此前直接写入 `bin/lark-cli-shim.py`、`bin/lark-cli` 启动器和
  `.deerflow-lark-cli-runtime.json`；沙箱会把启动器 `chmod 0o755` 并执行它，写入中途
  崩溃会留下可执行残片，JSON 标记同样可能被写坏。现在发布时会先在同一目录写临时文件、
  `fsync` 后用 `os.replace` 替换到位，与存储后端的既有模式一致；发布失败时原有运行时
  保持完好。([#6618])

- **MCP：** 以完全相同的配置删除再重新添加一个 MCP stdio 服务器，现在会强制其会话在
  每个 Gateway worker 上重新绑定，堵上了 ABA 漏洞：错过两次中间写入的 worker 因为
  最终生效配置看起来未变而继续保留旧的持久会话。`extensions_config.json` 中现在会在
  `mcpServers` 旁边持久化一个严格的 `mcpLifecycle` v1 块——部署中每个受影响的 stdio
  服务器获得一个不透明的 128 位令牌，删除会留下墓碑记录——而缓存刷新、发现认领、
  发布检查和已提交配置的交接都以它为准对账，即使连接指纹和最终快照一致也会把绑定纪元
  向前推进。同样的“原始配置读改写加生命周期规划”协议现在适用于全部五条 Gateway
  MCP 写路由和 `DeerFlowClient.update_mcp_config()`，本地绑定栅栏在配置锁释放之前
  安装；个人域保持不变，未发生变化的 legacy 服务器继续使用确定性的内存基线，而不会
  收到多余的新令牌；滚动升级期间，在 legacy 写入方退役之前，配置写入必须发往具备生命
  周期感知能力的 worker。([#6617])

- **技能：** 字符串字段中包含 U+0085、U+2028 或 U+2029 的技能历史现在能被正确读回。
  `append_history()` 以 `ensure_ascii=False` 写出 UTF-8 JSONL，这些字符因此会合法地
  出现在已保存的内容中，但 `read_history()` 用 `str.splitlines()` 切分记录，会把它们
  当作记录边界，对合法历史抛出 `JSONDecodeError`——连带使自定义技能的历史与回滚处理
  一起失效。现在本地存储和用户级存储都只按 LF 切分记录；写入方、历史 schema、排序、
  加锁、鉴权与回滚逻辑均不变，畸形记录仍会抛错。([#6615])

- **utils：** 文本提取现在会跳过 `type` 不是字符串的响应块，而不是在它上面崩溃。
  LangChain 的 `AIMessage` 可能在块的 `type` 字段中携带列表或映射，而提取会对该值做
  哈希，在后面的有效文本能返回之前就抛出 `TypeError`——input-polish 路由因此以
  HTTP 503 暴露了这个问题。提取现在改为直接比较两个允许的块名而不做哈希，未知块被
  跳过，有效的 string、text 和 output-text 块保持原有顺序和换行分隔。([#6614])

- **workspace-changes：** 无论进程先导入哪个模块，`import deerflow.workspace_changes`
  都能正常工作。#6282 在 `workspace_changes/api.py` 中加入的顶层
  `from deerflow.runtime.user_context import AUTO, _AutoSentinel` 使该包首次被导入时
  会执行 `deerflow.runtime` 的 `__init__`，其 `.runs` worker 又会为
  `capture_workspace_snapshot` 反向导入 `workspace_changes`——此时包的 `__init__.py`
  还在执行第一条语句、名字尚未绑定，因此导入以循环导入 `ImportError` 失败（先导入
  `deerflow.runtime` 会碰巧掩盖该问题）。`get_workspace_changes_response` 的再导出
  现在通过模块级 `__getattr__` 惰性解析，与 `deerflow/subagents/__init__.py` 使用的
  模式相同；公开调用点不受影响。([#6608])

- **MCP：** MCP 的 `ResourceLink` 结果不再以 URL 来源的 `file` 块形式送达模型，已被
  毒害的对话线程也会在下一轮自愈。转换层此前把 `ResourceLink` 条目转换为携带 `url`
  键的 `file` 块，但 Chat Completions 只接受 base64 或 file-id 形式的 file 块，于是在
  紧接着的下一轮，langchain-core 的 OpenAI 转换器会对任何带 `url` 键的 `file` 块抛出
  `ValueError: OpenAI Chat Completions does not support file URLs.`，之后每一轮都以
  回退错误作答——没有任何办法挽救该线程。转换现在把 `http(s)` 的 `image/*` 链接保留
  为图像块，把其余所有链接变成 `[Resource: name (mime) available at url]` 文本占位符，
  结构化链接保留在产物的 `resource_links` 键下；`data:`/`blob:` URI 退化为不含位置的
  占位符，并从 `resource_links` 中移除。占位符中的位置要经过新模块
  `deerflow.tools.resource_placeholder` 中的 `model_visible_location` 门槛，因此原始
  `file://` URI、裸主机路径或 Windows 盘符路径不再泄漏进模型可见文本。注册在主导链、
  子智能体链和 SDK 工厂链上的读取时 `ModelContentCompatibilityMiddleware` 只在请求
  视图中把 URL 来源的 `file` 块（任意角色，`url` 键存在即使为空）和不可抓取 scheme
  的图像块改写成同样的规范占位符——checkpoint 保留原始块，因此被卡死的线程无需迁移
  即可自愈，持久化的畸形 URL 会被降级而不是抛错。产物注册表消费 `resource_links`，
  并跨来源对句柄去重。([#6606])

- **流式：** Redis 流订阅者对比流中最新保留条目更新的重连 `Last-Event-ID` 现在会显式
  上报重放缺口，而不是在它上面等待。此前重放缺口处理只检测早于保留历史的游标，因此
  一个语法合法但指向未来的游标会让 `XREAD` 一直等待其后的事件——即使运行的结束标记
  早已发布，仍会无限心跳下去。在既有的原子保留历史快照期间，比最新保留事件 ID 更新的
  游标现在会发出携带保留边界的现有 `StreamGap` 事件并停止，活跃流和已结束流均适用。
  ([#6605])

- **groundroute：** GroundRoute 的 `web_search` 与 `web_fetch` 在归一化之前先
  校验 HTTP 成功响应的载荷，返回提供方结构化的格式错误，而不是抛出原始异常。
  此前两个工具在请求的 `try`/`except` 之外读取载荷，任何不符合文档所述
  `results[]` 对象结构的响应体都会以 `AttributeError`/`KeyError` 冲出工具
  边界——一次带堆栈跟踪却毫无可用信号的失败工具调用，而其它内置提供方此时返回
  的是“unexpected response format”错误。现在顶层不是对象、`results` 不是列表、
  或非空列表中不含任何对象都返回格式错误；合法列表中的非对象条目按顺序跳过；
  缺失、null 与空的 `results` 仍返回 `No results found`。格式错误日志只携带
  畸形容器的类型——绝不包含查询、URL、凭据或载荷值；`web_fetch` 会把非字符串的
  `content` 转为文本，缺失的标题渲染为空，而不是抛出 `TypeError` 或渲染出
  `# None`。([#6603])

- **acp：** 以裸启动器名（`command: npx`、`mcode` 等）配置的 ACP 智能体现在能
  在 Windows 上启动。此前配置的字符串被直接交给 ACP SDK，由它用
  `asyncio.create_subprocess_exec` 启动——该 API 不做 `PATHEXT` 查找——因此
  npm 的 `.cmd` 垫片永远找不到，对一个已安装且位于 `PATH` 的启动器，工具报
  “Command 'npx' was not found on PATH”，除非运维硬编码绝对的 `.cmd` 路径，
  否则该集成在 Windows 上无法使用。现在 `invoke_acp_agent` 在把命令交给传输层
  之前，会先用 `shutil.which` 解析裸的 `acp_agents.<name>.command`（经
  `asyncio.to_thread` 在事件循环外运行），与 MCP Python SDK 对 stdio 服务器
  命令做的归一化一致；含路径分隔符的值原样通过；未命中的名称保留配置值，安装
  指引仍能触发；`_format_invocation_error` 的修复建议文本仍指名配置的命令。
  ([#6598])

- **checkpoints：** Redis 检查点历史缓存中的损坏条目现在退化为缓存未命中，而不
  是中断历史解析。此前 `RedisCheckpointHistoryCache.aget_many()` 对所有非空
  缓存值的切分与反序列化毫无防护，一条畸形条目会从这个纯性能缓存中直接抛出，
  而不回退到权威 saver。现在每条缓存独立解码，畸形序列化或意外的条目形状按
  未命中计；混合批次中的有效命中保持不变，命中/未命中统计准确。([#6592])

- **沙箱：** 远程沙箱提供方对 `read_file` 行号范围的切分现在与 `LocalSandbox`
  一致。E2B、BoxLite、Tenki 与 OpenSandbox 提供方此前用 `str.splitlines()` 切分
  范围读取，该函数还会在裸 `\r`、`\f`、`\v`、`\x85`、` `/` ` 及其它控制分隔符处
  断行，因此同一个行号 N 在远程与本地沙箱指向不同的行：更新以裸 `\r` 结尾的
  进度日志读出来是截断的，而标记里写的是 `start_line=30`；在这些提供方上
  `read_file(start_line=30)` 返回的却是第 15 行的下半段。新增
  `sandbox/read_file_contract.py` 中的 `split_file_lines(content)` 只按
  `"\n"` 切分，并像 `LocalSandbox` 一样去掉行尾的 `\r`，因此始终与
  `count_file_lines` 一致；四个提供方都用它切分，钳制与拼接逻辑不变。([#6585])

- **智能体：** 产物文本检测不再截断查询串或片段中含类文件扩展名的远程文件 URL。
  此前检测在扩展名处把 URL 切断，产物句柄因此给后续工具提供了另一个 URL，破坏
  下载或带签名的查询参数。现在先完整捕获 HTTP(S) URL 词元，再检查解析出的路径
  是否以受支持的文件后缀结尾，查询串与片段保持完整；仅出现在主机名、查询或
  片段中，或作为更长路径里类文件前缀出现的扩展名会被拒绝。常见 CJK 收尾标点
  只在自由文本扫描中剥除；后缀匹配不区分大小写，同时保留原始 URL。([#6574])

- **e2b：** E2B grep 结果保留文件名中的冒号，且 E2B 的 `grep` 与 `glob` 都只按
  LF 切分返回的记录。此前 grep 解析器在头两个冒号处切分 `filename:line:text`，
  形如 `2026-10-09T13:45:00.txt` 的时间戳文件名会返回成不存在的路径
  `2026-10-09T13`、行号 45，而不是真实文件的第 2 行；其它含冒号的文件名则悄悄
  丢失匹配。结果循环还使用 `splitlines()`，它把垂直制表符、换页符、回车与
  Unicode 分隔符都当作记录边界，造成路径错误、glob 结果缺失或 grep 内容被
  截断。现在 grep 命令用 `--null` 界定文件名，解析器只在该定界符之后切分行号
  与内容；匹配文本中的冒号、glob 过滤与既有结果上限的语义保持不变。([#6573])

- **运行时：** 当自定义 `RunStore` 覆写仅通过含糊的 `**kwargs` 接受请求标识时，
  keyed resume 准入现在失败关闭（fail closed）。#6499 的兼容门把 `VAR_KEYWORD`
  参数当作存储支持私有恢复标识的证明，但这只能证明调用不会抛 `TypeError`：
  兼容包装器可以悄悄丢弃该关键字，带着幂等 key 准入这次运行却不设置
  `idempotency_request`，重试时无法证明命令匹配，于是返回 409 而不是复用原
  运行。仅接受 kwargs 的覆写现在必须在真正定义
  `create_thread_operation_atomic()` 的类上显式声明
  `supports_idempotency_request_kwargs = True`（从实现持有者解析，而不是盲目
  继承）才能加入；显式的 `idempotency_request` 参数仍是能力声明；含糊的存储在
  任何持久准入之前返回既有的 503 能力错误。([#6571])

- **运行时：** `RunJournal.flush()` 现在在清空之前先向事件循环让出一次，一次
  运行的最后一次跨线程中间件事件不再在 Python 3.13+ 上丢失。CPython gh-105836
  （已回移到 3.13）让 `_chain_future` 在目标循环就是正在运行的循环时同步复制
  executor future 的结果，因此当 worker 在其 future 被链接之前就完成时，
  `await asyncio.to_thread(...)` 可以不经让出直接返回——worker 用
  `call_soon_threadsafe` 排队的回调此刻仍待处理，而缓冲为空的 `flush()` 从不
  让出让它们落地，排队的事件就在 `_detach_runtime_dependencies()` 期间丢失。
  多出的这次让出在 3.12 上是无操作；已交给属主循环的事件在所有受支持的
  Python 版本上都会提交。([#6565])

- **子智能体：** 持久子智能体批次的停机清理现在能在调用方被取消之后继续存活。
  #6517 加入的批次停止在取消 poller 与条目任务后直接 await 它们，而 Gateway
  有界的 `asyncio.wait_for()` 会在停机期限到达时取消 `stop()` 调用方——该取消
  经 `gather()` 传播进服务自有的任务，而它们当时正在清理自身，导致后续
  `stop()` 无法加入最初的清理、子智能体被拆除后条目簿记可能仍处于被持有状态、
  重启也没有可靠的生命周期边界。现在每次停止世代拥有一个对所有调用方屏蔽的
  清理任务；并发与重试的 `stop()` 调用方加入同一次清理，而不是各自发起竞争性
  取消；共享清理完成前 `start()` 一直被栅栏挡住；清理失败对后续生命周期调用
  仍然可见。Gateway 的 5 秒停机钩子仍按时返回，服务自有的清理在底下继续。
  ([#6552])

- **brave：** Brave 网页搜索现在能兜住畸形的响应载荷，而不是让工具调用失败。
  此前校验只覆盖顶层响应，并假定 `web` 是对象、`results` 是对象列表，因此嵌套
  的错误类型会抛出 `AttributeError`，或被误报为“No results found”；本可使用的
  结果列表中的一条非对象记录会让整个调用失败并丢弃有效结果。现在嵌套容器——
  包括错误但为假值的类型——返回既有的结构化格式错误；非对象记录被跳过，有效
  对象、顺序与字段默认值保持不变；不含可用对象的非空列表返回格式错误；缺失、
  null 或空的容器仍返回 `No results found`。([#6550])

- **沙箱：** 本地沙箱现在把 Git Bash/MSYS 的命令输出按 UTF-8 解码，Windows 上的
  CJK 及其它非 ASCII 工具输出不再乱码。Git Bash 总是向管道写入 UTF-8，但解码器
  使用主机代码页（zh-CN 主机上为代码页 936），又因以 `errors="replace"` 解码而
  从不报错——`execute_command("echo 你好世界")` 悄悄把乱码交给模型。
  PowerShell 分支此前已固定 UTF-8（#5440）；`cmd.exe` 与其它 shell 保持按
  locale 解码，POSIX 行为不变。([#6548])

- **沙箱：** E2B 提供方在重连确认虚拟机已消失时释放该沙箱的本地容量槽位，而不是
  泄漏到重启为止。此前对一个已被回收的虚拟机，`Sandbox.connect()` 抛出可信的
  “sandbox not found”错误时，`_reconnect_live_client()` 释放了部署级（Redis）
  槽位却仍重新抛出异常，`_evict_oldest_warm()` 便把这个已确认消失的结果归为
  未知状态失败：保留驱逐墓碑、从不调用 `_end_transition_locked()`，每次重试都
  泄漏一个本地 `transitioning` 槽位——一旦 `replicas` 个槽位全部泄漏，所有工具
  调用都以 `SANDBOX_CAPACITY_EXCEEDED` 失败，而 `active=warm=reserved=0` 又让
  该错误从自身文本无从诊断。现在 `_reconnect_live_client()` 对可信的已消失
  错误返回 `None`，warm 驱逐、warm 回收、远程发现与对账由此进入既有的
  `client is None` 清理路径（丢弃墓碑、释放 transitioning 槽位、重试获取）；
  未知状态的错误仍保留槽位，以维持防超卖保护。`SandboxCapacityExceededError`
  还在其属性、详情与等待超时消息中带上 `transitioning` 计数，满容量报告而毫无
  活动时可以自解释。([#6547])

- **事件：** JSONL 事件存储在运行被删除时保留线程的序号下限，重启后的序号恢复
  不会复用已删除的序号。此前恢复只看到幸存的文件，读取 `after_seq=2` 的客户端
  随后会错过新追加、而序号被复用为 1 或 2 的消息。现在在删除非空运行之前，先
  在既有的循环外变更栅栏下以原子替换方式把线程下限写入 `runs/.seq-watermark`；
  重新打开时取该下限与幸存运行记录的最大值（legacy 目录仍然可用）；整线程删除
  会重置下限；水位发布失败让运行保持原样；损坏的水位按失败关闭处理。DB 后端
  本来就能在运行删除后保住下限。([#6546])

- **模型：** Claude 适配器不再在单次请求准入内部重试。启用 Claude 请求准入后，
  工厂已禁用 SDK 重试，但适配器自己的重试循环仍会在一次准入内发送额外请求——
  通过公开的同步与异步模型调用，用一个带 `Retry-After: 0` 的合成 429/500 响应
  即可复现。现在只要使用 DeerFlow RequestAdmission，包装器的重试循环就被禁用，
  重试交由每次尝试都会被准入的中间件处理，配置与调用方的重试设置都无法重新
  启用它；未启用准入的模型与无关的自定义限流器保持既有重试策略。([#6545])

- **存储：** 文件系统 blob 写入成功后，即使为元数据 sidecar 分配失败也保持
  成功。blob 存储把 JSON sidecar 视为附属信息，但其临时文件的分配位于尽力而为
  异常处理之外，那里的 `OSError` 会在内容已原子发布之后仍报告写入失败；对已
  存在而缺失 sidecar 的内容重试时，还会泄漏原始 `OSError`。现在 sidecar 分配
  失败保留既有的警告，临时文件仅在已分配的情况下清理；内容分配或发布失败仍
  抛出 `BlobWriteError`。([#6538])

- **support-bundle：** 当检出目录的 `.env` 无法读取或不是合法 UTF-8 时，
  support-bundle 收集仍保留线程诊断信息。此前 `PermissionError` 与
  `UnicodeDecodeError` 会从 `_thread_data_roots` 逃逸，恰恰在本地配置损坏、
  最需要排查的时候中止收集。现在先完整读取 `.env` 再解析，文件系统或解码失败
  回退到继承的路径设置与默认存储布局；不会应用残缺的 dotenv 赋值，不导出任何
  机密；合法文件的解析与启动器优先级不变。([#6536])

- **llm-text：** 推理标签清理现在在带引号的属性之外定位开定界符，形如
  `<think note=">"/>` 的空标签不再吞掉其后的答案。此前两个清理函数都把第一个
  带引号的 `>` 当作开始标签的结尾，把这个标签视为未闭合的推理段，对
  `<think note=">"/>{"answer":"yes"}` 这类输入返回空字符串。现在开定界符
  在单引号与双引号属性之外查找；带此类属性的自闭合标签会保留其后的答案；共享
  的前向扫描器保持既有的标签名边界与悬挂块行为。([#6535])

- **上传：** 上传列表现在会跳过在目录扫描与 stat 调用之间消失的文件，而不是让
  整个请求失败。`list_files_in_dir` 先做一次 `os.scandir` 扫描、再对每个幸存
  条目执行 stat，因此任何并发删除——另一个 worker 的删除请求，或暂存清扫回收
  过期的 `.part`——都会变成逃出处理器的 `FileNotFoundError`，让列表端点对整个
  线程返回 500。容错范围限定在预期竞态的 errno
  （`ENOENT`/`ENOTDIR`/`ELOOP`），与 chmod 路径已有的替换竞态策略一致；
  `EACCES` 等操作性错误仍然向上传播，真实的权限问题保持可见。([#6533])

- **前端：** 对话导出现在下载完整的持久化历史，而不只是当前视图中已加载的轮次。
  聊天页头此前只导出 `thread.messages`（已加载的历史窗口），侧边栏导出
  `getState().values.messages`（上下文压缩后会缩小），因此重新打开长对话后不
  向上滚动就导出——或在压缩之后导出——会悄悄漏掉更早的轮次，同时仍报告成功。
  现在两个入口在生成 Markdown 或 JSON 文件之前都读取全部持久化的
  `/messages/page` 分页（按端点每页最多 200 行），复用既有的按时间分页合并与
  消息同一性去重：重复身份保留最新内容，同时 `mergeMessages` 恢复其最早的
  可信序号位置。分页失败或游标不再前进会让导出失败，而不是下载残缺的记录；
  读取期间导出控件禁用（聊天页头控件还要等流式结束）；公开/静态演示保留其
  本地 fixture 导出路径。([#6530])

- **e2b：** E2B grep 的文件名过滤器现在作为单个未经改动的参数传给 shell。此前
  `--include` 参数由调用方的 `glob` 过滤器不加引号拼出，因此限定
  `release *.txt` 的搜索在真实的 `release notes.txt` 上失败，内嵌引号导致
  shell 解析错误，`$` 还可能经变量展开悄悄改变过滤器。现在过滤器用
  `shlex.quote` 加引号，与 OpenSandbox 的既有处理一致；通配符匹配与以根目录
  为基准的目录范围限定不变。([#6529])

- **渠道：** 过期的 `ChannelService.start()` 不再能在停机完成后复活服务。此前
  `start()` 只在 await `manager.start()` 之前检查 `_stopping`，然后无条件设置
  `_running=True`，因此 `stop()` 若在 manager 启动的 await 期间完成，就会把
  一个活着的 manager 留在停止流程之外——以今天无 await 的 manager 启动并不会
  触达该路径，但这正是 #6503 评审指出的检查/执行间隙。现在启动时捕获一个停机
  世代号，`stop()` 一开始就递增它；`manager.start()` 之后发现启动已过期则
  拒绝，即使 `_stopping` 已被清除也一样；并通过 `manager.stop()` 排干刚启动的
  manager，而不是把服务标记为运行中。([#6521])

- **子智能体：** 在 `SubagentBatchService.stop()` 仍在清理时，并发的 `start()`
  不再能另起一个替代的批次 poller。此前 `stop()` 在 await 旧 poller 的拆除
  之前就清掉 `self._poller`，竞争的 `start()` 因此看不到 poller，清除共享停止
  事件并启动一个可能比原 `stop()` 活得更久、与持久批次领取相重叠的 worker。
  现在旧 poller 引用在其停止清理完成之前保持被持有；停止期间的 `start()` 抛出
  明确的生命周期错误；栅栏在停止被取消或失败后依然存在，后续 `stop()` 可以
  重试清理。([#6517])

- **运行时：** 对刚启动的运行执行带回滚的取消，不再删除线程的检查点。此前
  `cancel?action=rollback`（或 `multitask_strategy="rollback"`）在运行离开 `pending`
  之后、worker 捕获运行前回滚点之前到达时，会留下 `rollback_point` 为 `None` 且
  `snapshot_capture_failed` 仍为 `False` 的状态——这与从未有过检查点的线程无法
  区分，而后者是唯一允许回滚合法调用 `adelete_thread` 的情形——于是长期对话被重置
  为空状态。现在捕获从一开始就是 fail-closed：`snapshot_capture_failed` 初始化为
  `True`，只在 `_capture_rollback_point` 完成后才清除，因此在捕获之前或期间发生的
  取消会跳过回滚（检查点得以保留），运行仍以 `error`/“Rolled back by user”终结。
  捕获完成但返回 `None` 时，保留文档所述的重置为空语义。([#6513])

- **智能体：** 异步文件门等待者不再让默认执行器饥饿。此前并发文件调用可能把执行器
  填满等待同一个先读后写门的调用者，而持门者自己也需要该执行器来检查文件或附加
  读取标记，双方都无法推进，无关的 Gateway 上下文用量请求也排在其后。现在异步
  等待者等待各自的、与事件循环无关的信号，同步与异步调用保持相同的
  per-scope/path 互斥；取消等待者会移除其信号，而不会释放另一个调用者的门；已派发
  的检查与读取标记工作仍会在解锁前处理完毕。先读后写策略与工具结果不变。([#6511])

- **scanner：** 文件扫描器的解码文本预览缓存现在原子地发布。此前
  `_cache_text_file` 就地写入 `sha256(virtual_path)` 键下的条目，而调用者把该路径
  当作文件内容对外提供，因此一次中途失败的写入会留下截断的条目，之后每次读取都把它
  当作预览返回，没有任何环节重新校验。现在发布经由临时文件加 `os.replace` 完成
  ——仓库对这类失败会损坏的文件已在使用的模式；发布失败时保留原有条目。([#6510])

- **llm：** 推理标签清理不再截断名称仅以“think”开头的无关标签。此前 `<think\b`
  边界会匹配更长标签名内部的标点，因此合法的 suggestions 负载
  `["How does <think-tank> work?"]` 在解析前就被切断，suggestions 路由返回空列表；
  在润色草稿中，无关标签还可能一路吞掉可见内容，直到后面某个真实推理块的闭合标签。
  现在边界要求精确的 `think` 名称之后是空白、`>` 或输入结束；属性处理、大小写
  不敏感清理、未完成开头摘要的抑制以及前向扫描器都保持不变。([#6505])

- **渠道：** 在 `ChannelService.stop()` 正在关闭服务时，渠道重启不再能发布新实例。
  此前 `stop()` 先把服务标记为已停止、再等待管理器/渠道拆卸，而
  `restart_channel()` 仅由 per-channel 锁串行化，因此一次重启在某个 await 之后恢复
  执行时，发布的渠道是停止流程从未快照过的，服务可能在仍有一个渠道运行的情况下
  返回已停止。现在引入显式的 `_stopping` 生命周期状态，在关闭工作开始前进入、只在
  完全停止后清除，并在设置之前和即将发布新实例之前都对 `start()` 与
  `_start_channel()` 形成栅栏；上一次关闭未完成时 `start()` 会被拒绝。([#6503])

- **渠道：** 出站消息只投递给其派发开始时已接纳的监听器集合。此前
  `MessageBus.publish_outbound()` 在等待每个回调的同时遍历活跃监听器列表，而每次
  await 都会让出事件循环，因此派发中途注册的监听器会收到一条派发早于其订阅的消息。
  现在每次派发都基于调用开始时取得的快照进行，监听器计数日志与回调投递都使用该
  快照。([#6502])

- **网关：** 带键（keyed）resume 的重试现在是幂等的。运行执行让 `command.resume`
  优先于 `input`，而幂等复用此前只比较存储的与重试的 `input`，因此两个
  `input=null` 的不同恢复决定可能复用同一个运行。现在带键 resume 的准入会在新增
  可空列 `runs.idempotency_request_json`（迁移 `0036_run_idempotency_request`）中
  持久化一个带版本的 strict-JSON SHA-256 标识，并比较实际的恢复命令：该标识保留
  JSON 类型（`true`、`1`、`1.0` 互不相同），规范化对象键序，拒绝非有限数、循环引用
  和非字符串键，且绝不持久化恢复负载。SQL 在对活跃线程行应用 `interrupt` 或
  `rollback` 之前，先解析并锁定已存在的进程级幂等键；新写入方让公开的
  `kwargs.input` 保持 `null`，新读取方对旧版标识形态做净化，因此混合版本的滚动升级
  不会暴露摘要或合成 input；无法持久化该标识的旧式自定义 `RunStore` 会在持久准入
  之前以 503 fail-closed。([#6499])

- **模型：** MindIE 的同步流现在遵循该提供方的异步兼容契约。此前公开的同步流继承
  通用路径，绕过了 MindIE 的消息归一化、XML 工具解析和转义换行处理；启用工具的
  回退路径继承了 `streaming=True` 默认值，尽管 MindIE 不支持原生的工具调用流。
  无工具的同步流保持原生流式与感知围栏的换行解码器；启用工具的同步与异步流显式
  请求非流式的后端生成并复用现有的模拟分块器，保留工具调用与终止用量。([#6497])

- **vllm：** 旧版 `thinking` 归一化器不再修改调用方拥有的 `extra_body`。此前复用
  同一个请求字典并把 `thinking` 从 `true` 切换为 `false` 时，第二个请求仍会发送
  `enable_thinking=true`，且请求构造会改写模型保存的默认值。现在归一化在请求自有的
  副本上进行；显式 `enable_thinking` 保持优先，无关字段得以保留。([#6496])

- **部署：** `$DEER_FLOW_HOME` 不可写时，`scripts/deploy.sh` 现在会快速失败并给出
  可操作的提示。此前开发栈（`make docker-start`）可能以 root 创建
  `backend/.deer-flow`，之后 `make up` 在持久化生成的 `BETTER_AUTH_SECRET` 时深入
  运行中途才以一句单纯的 `Permission denied` 中止。现在紧跟
  `mkdir -p "$DEER_FLOW_HOME"` 之后执行可写性预检，失败即退出码 1 并指明属主不匹配
  及 `chown -R 1000:1000` 的恢复办法；`down` 不做该预检，因此拆除栈永远不会被权限
  阻塞。([#6488])

- **MCP：** 有效的 MCP 配置变更现在只退役受影响的部署 stdio 会话，而不是整个会话
  池。此前 `extensions_config.json` 的自动失效会在任何变更时拆掉所有持久会话，哪怕
  只是展示用的元数据编辑，把无关服务器一并断开。现在绑定通过
  `build_server_params()` → `normalized_connection_fingerprint()` 调和：未变更的
  服务器保留其绑定、会话与属主，变更或移除的服务器推进其 epoch 或收到墓碑，工具
  列表变更仍会失效并重建工具缓存。已应用的 MCP 修订与已发布的工具快照分开跟踪，
  因此发现处于 pending、失败或已取消时，连续编辑仍会推进 epoch；首次认领与共享
  重置的竞态会原子地退役未列入的部署绑定，包括首次工具发现之前建立的持久任务绑定；
  `validate_mcp_task_config_snapshot()` 在安装 epoch 前拒绝被 Gateway 冻结的任务
  服务器修订，并回退到保守的完整重置；同步的 `get_cached_mcp_tools()` 读取方在
  等待进行中的发现之前先完成已退役池的清理。仅涉及技能的变更，以及等价的配置、
  路径与传输写法，仍不会触发退役。([#6487])

- **support-bundle：** 线程清单现在能在配置的运行时主目录中定位线程。此前支持包
  收集只搜索检出本地的 `.deer-flow` 目录，而运行时遵循 `DEER_FLOW_HOME`，因此设置
  自定义主目录时，报告会声称存在的线程缺失，或选中检出处一份过期的副本。现在非空
  的 `DEER_FLOW_HOME` 被独占地用于跨 legacy 与用户作用域布局的线程查找，相对主目录
  从检出根解析；覆盖未设置或为空时，两种检出布局仍继续使用。路径设置从检出的
  `.env` 读取但不导出其中的密钥（shell 导出保持优先；主目录未设置时遵循
  `DEER_FLOW_PROJECT_ROOT`），外部主目录显示为 `{DEER_FLOW_HOME}` 标记而不是其
  宿主机绝对路径。([#6486])

- **check：** `make check` 的依赖诊断现在能在非 UTF-8 主机上处理 Unicode 输出。
  此前脚本用 locale 编码解码工具与 pnpm 输出，因此一条含 Unicode 的 pnpm 失败诊断
  会让检查器崩溃而不是报告失败原因，继承的限制性 `PYTHONIOENCODING` 还可能让其
  Python pnpm 运行器完全不输出诊断。现在工具与 pnpm 输出以 UTF-8 捕获，无效字节用
  替换字符处理，Python 运行器把输出编码固定为 `utf-8:backslashreplace`，同时保留
  环境的其余部分。([#6485])

- **模型：** MindIE 无工具的原生流式现在能在围栏代码内保留转义换行。此前
  `_astream` 对每个 chunk 独立应用 `_decode_escaped_newlines_outside_fences`，而该
  辅助函数在其输入上配对 ``` 分隔符，token 大小的 chunk 几乎不可能同时包含两个
  分隔符，因此流式回复中的每个字面 `\n`——包括围栏内的代码——都在流和持久化的
  消息中变成了真实换行，与非流式及工具模拟路径不一致。现在流在一个补全的各 chunk
  之间携带围栏状态，并在围栏外复用同一个一次性辅助函数，对跨 chunk 边界分裂的末尾
  不完整 ``` 或 `\` 先行扣留，等下一个 chunk 再决定；在未闭合围栏内结束的回复保留
  其转义。([#6478])

- **事件：** 数据库运行事件存储在运行被删除后不再重复发放序号。此前
  `DbRunEventStore` 从幸存行的最大值计算下一个 `seq`，因此 `delete_by_run()` 之后
  的下一次写入会复用已发放的 seq，对用 `after_seq` 翻页的客户端不可见。现在由
  持久化的 per-thread 高水位表 `run_event_thread_seq`（迁移
  `0034_run_event_seq_watermark`，从现有 `run_events` 回填）以
  `max(row_max, watermark) + 1` 供 `put`、`put_batch` 和 `put_if_absent` 使用；
  `delete_by_run()` 保留高水位，整线程删除（`user_id=None` 的 `delete_by_thread`）
  会移除它，使重建的线程从 seq 1 重新开始，与 memory 和 JSONL 后端一致。([#6477])

- **渠道：** 并发的 IM 附件上传不再互相覆盖。此前入站摄取在下载附件之前扫描既有
  文件名，因此另一个上传在下载期间占用同名文件时，第一个文件被截断——包括
  Gateway 刚发布的文件——而两个调用者都报告成功。现在 IM 写入用
  `O_CREAT | O_EXCL` 认领文件名，并经既有的后缀辅助函数重试冲突，以最终名称返回
  元数据；飞书和钉钉的内嵌上传对竞争发布使用同样的独占写入重试，带 Gateway 临时
  转换链接的普通文件也计为冲突。其他调用者保持共享写入器的默认替换行为，该行为仍
  拒绝硬链接。([#6476])

- **MCP：** 携带不可用 `expires_in` 的令牌响应现在回退到文档所述的一小时默认值，
  而不是令牌获取失败。此前 `OAuthTokenManager._fetch_token()` 只防护
  `TypeError`/`ValueError`，因此两种由服务端控制的形态会抛出未捕获的
  `OverflowError`，MCP 服务器始终收不到其 `Authorization` 请求头：一是非有限的
  `expires_in`（`json.loads` 接受 `Infinity`，`int(float("inf"))` 会溢出），二是
  超出 `timedelta` 可表示范围的 JSON 整数。现在 `OverflowError` 加入转换防护，超出
  `timedelta` 范围的有效期视为不可用；合法值不受影响。([#6473])

- **上传：** 上传文档的大纲现在跳过根级 HTML 注释块。此前注释内容会变成大纲条目，
  注释内的代码围栏可能压制注释之后的真实标题，隐藏标题还会耗尽大纲上限。现在流式
  抽取器会跳到第一个闭合标记行：注释内容不影响围栏代码状态，围栏代码内的注释标记
  不会开启注释块，标题样式、物理行号、文件字节与大纲上限都保持不变。([#6470])

- **项目：** 在原生 Windows 且 `LongPathsEnabled=0` 时，文档存储现在可在
  `MAX_PATH` 之外工作。此前内容寻址的文档布局在深层工作区或长文件名下会超过
  `MAX_PATH`，导致暂存、下载、恢复与清除以 `WinError 3`/`206` 失败。现在项目文件
  系统根在拼接文档目录与文件名之前改用绝对的 Windows 扩展长度 drive/UNC 路径
  ——POSIX 路径、持久化的 `stored_relpath` 值与 Docker 挂载路径保持原写法，因此
  无需存储迁移——启动调和也用同样的写法枚举用户根，深层工作区不再残留过期的暂存
  文件。已有的 `\\.\` 设备与 `\\?\` 扩展命名空间原样通过，symlink 约束保持不变，
  在 Windows 上被跳过的 12 个 MAX_PATH 阻塞 I/O 锚点重新运行。([#6467])

- **上传：** 大小写变体的上传文件名在大小写不敏感的文件系统上不再冲突。此前文件名
  认领辅助函数按大小写敏感比较名称，因此在大小写不敏感的主机上，`Report.txt` 之后
  的 `report.txt` 会静默替换第一个文件，而两次保存都报告成功。现在大小写变体（包括
  带数字后缀的候选名）都视为冲突——第二个 `report.txt` 变为 `report_1.txt`——并有
  入站附件回归测试验证两份负载仍可在其报告的名称下取用。([#6466])

- **沙箱：** `sandbox.environment` 现在能作用于默认本地提供方的沙箱。此前该字段
  （`$VAR` 引用从宿主机环境解析）只被 AIO 提供方消费，因此在
  `LocalSandboxProvider` 上，随附的 `video-generation` / `image-generation` 技能没有
  文档所述的途径获取其提供方 API key，在默认部署的仪表盘中无法使用（环境继承按
  策略被清除，且两个技能都未声明 `required-secrets`）。现在
  `LocalSandboxProvider` 在初始化时一次性解析该映射，`LocalSandbox` 经既有的
  `build_sandbox_env(injected=...)` 授权注入通道叠加它——与请求作用域密钥相同的
  语义，因此注入条目能在 `*KEY*`/`*SECRET*`/`*TOKEN*` 清除中幸存，`os.environ` 中的
  平台凭据仍绝不泄漏，键冲突时请求作用域的值获胜。未配置时保持原先的纯清除行为。
  ([#6463])

- **中间件：** 非有限的 `Retry-After` 提示不再让整个运行中止。此前
  `_extract_retry_after_ms` 的数值分支只防护 `TypeError`/`ValueError`，因此形如
  `1e999` 的数值型但非有限的提示（`float()` 将其解析为 `inf`）会让
  `int(float(raw) * multiplier)` 抛出 `OverflowError`；由于该辅助函数运行在重试循环
  的 `except Exception` 处理器内，新抛出的异常也一并逃逸，运行没有回退到抖动退避
  而是直接中止。现在该分支也捕获 `OverflowError`，与其他畸形提示一样将其视为不可
  用；同一辅助函数中的日期解析回退此前已防护该情况。([#6455])

- **MCP：** 被取代的 stdio 服务器绑定现在在会话池边界处被围栏隔离。此前 stdio
  工具包装器可能比创建它的配置纪元活得更久：旧包装器可以在服务器的连接身份
  被取代后仍指向该服务器；进行中的创建者可以在绑定变更后才完成初始化并发布
  会话；持有旧单例的包装器可以在重置后向已退役的池创建新会话。现在每个
  `(ownership_domain, server_name)` 都携带一个不透明的 `ServerBinding` 纪元
  （stdio 身份是 transport、command、args、配置的 `cwd` 与配置的 `env` 的
  SHA-256 摘要，不暴露解析后的值）；`get_session()` 在准入、所有者晋升和
  await 之后的最终检查三处都拒绝已被取代的绑定；`reconcile_bindings()` 在池锁
  内原子地安装新纪元与墓碑、分离匹配的所有者，teardown reaper 在锁外保留被
  分离的所有者；`reset_session_pool()` 在替换单例之前先退役旧池。缓存初始化把
  其代际声明绑定到特定池，因此被取代的初始化者无法用陈旧指纹为替代池播种。
  ([#6435])

- **调度器：** 通知投递工作器的生命周期现在被串行化。此前 `stop()` 会在该轮询器
  真正退出之前就对其快照并清掉 `self._task`，并发的 `start()` 因此可能看不到
  任何持有的任务、清掉共享的 stop 事件，并在旧一代仍在运行时启动第二个轮询器
  ——两个投递循环同时持有 outbox，在重启或关闭竞态期间出现成对的并发
  claim/send 循环。现在 `start()` 和 `stop()` 在一把异步生命周期锁上串行执行，
  `self._task` 持续指向当前轮询器，直到该轮询器确实完成或被取消；且只有当被
  停止的任务仍是所持有的那一代时才清除持有关系。([#6433])

- **voice-input：** 对会裁剪最终结果的提供方，听写分段之间保持分隔。此前相邻的
  已定稿结果不加分隔符直接拼接，因此 `hello world` + `today is` 在输入框里
  变成 `hello worldtoday is`。现在对以空格分词的书写系统，每对相邻的
  final/interim 分段都用空格连接，同时保留中文/日文边界和提供方自带的空白；
  起始标点、闭括号和百分号不加分隔符直接附着（`done` + `, maybe` →
  `done, maybe`，`up to 50` + `%` → `up to 50%`），句读标点之后与引语前后仍
  保留空格（`Done.` + `Next` → `Done. Next`）。([#6432])

- **skillscan：** 位于命令位置的 `env` 现在会被正确分类，而不是一律读作环境
  变量转储。此前每个 `env` 都触发 MEDIUM 级的 `shell-env-dump` 发现，于是
  常见的 `env VAR=value COMMAND` 启动形态成为误报，而更严重的
  `curl ... | env bash`（会执行下载的内容）却从未落入
  `shell-curl-pipe-shell`。现在在选项、赋值、重定向、引号、命令替换和真实
  续行之后，裸 `env` 与 `env COMMAND` 得以区分；`curl`/`wget` 管道之后由
  `env` 启动的 shell 解释器会被识别，而非 shell 命令、注释、heredoc、无关
  管道、输入重定向覆盖以及 env 的仅退出选项保持安静。两条规则由同一个共享的
  有界线性分词器驱动，因此不可能互相矛盾，覆盖 GNU/BSD 带值的长短形式、集群
  与附着值、`-S`/`--split-string`，以及对抗性的长操作数链。([#6428])

- **沙箱：** 端口分配现在在 TCP 端口上限处停止。靠近 65535 的合法 AIO 起始
  端口可能耗尽剩余端口，随后 `PortAllocator` 会尝试 65536 并抛出未被捕获的
  `OverflowError`，而不是文档声明的耗尽错误。现在排他搜索的终点被限制在
  65536，搜索耗尽时抛出 `RuntimeError`；末端口分配、预留、释放以及
  `max_range` 限制均不变。([#6424])

- **智能体：** 结构化工具输出的预览现在有界。一个带 20,000 字符字段名的 JSON
  结果渲染成预览时会从 20,007 字符膨胀到 62,020 字符，因为该键在 shape、
  summary 和 example 路径中反复出现，破坏了外置节省上下文的初衷。现在 JSON
  显示标签用既有的 80 字符标量摘录预算缩写，路径用 420 字符文本摘录预算缩写；
  渲染出的概要正文（含截断提示）被限制在
  `max(840, preview_head_chars + preview_tail_chars)` 内；聚合预算放在公共
  渲染器上，其他被识别的格式和解析回退无法绕过。完整引用与 `read_file` 指引
  仍在被裁剪的正文之外，原始 head/tail 采样契约与外置文件不变，最初那个复现
  用例现在输出 2,263 字符。([#6422])

- **运行时：** 派生的运行摘要现在会略去开头的推理内容。此前带行内 `<think>`
  推理开头的回复在运行预览和定时任务通知里显示的是思考而非答案；思考很长时，
  日志的 2,000 字符上限还会把答案整个丢掉。现在先抽取答案、再对摘要限界；
  原始响应事件、消息和 token 用量不变，正文与代码中的字面标签保持原样，只有
  思考内容的响应仍保留之前有用的摘要，已存储的旧摘要不做迁移。重新生成既有的
  内容匹配回退同时接受历史原始摘要和新的可见摘要，基于事件的查找仍优先。
  ([#6419])

- **harness：** 重试单个失败条目不再恢复已暂停的批次。暂停屏障是一项调度契约
  ——操作者暂停批次是为了不让新工作被认领——但 `retry_item` 此前会无条件把
  批次翻回 `queued`，而调度器只从 queued/running 批次中认领，于是未被改动的
  兄弟条目会连同被重试的那条一起被认领。现在在已暂停批次中重试不会改动批次
  行：该条目重置为 `pending` 并等待，暂停状态跨重启保持，显式恢复之前不会
  调度任何新工作。在未暂停批次中重试的行为与之前完全一致。([#6417])

- **网关：** 定时任务的关闭现在与其他生命周期钩子一样有界。此前
  `ScheduledTaskService.stop()` 被 await 时没有期限，挂起的轮询或分发收尾
  可能无限期阻塞 Gateway lifespan，使 worker 无法干净地终止。现在关闭走与其他
  Gateway 服务相同的有界关闭策略，钩子超过宽限期时记录日志并继续收尾。
  ([#6409])

- **integrations：** Lark 集成的安装现在在取消时也会被排干。安装器把持久化的
  技能包写入放在工作线程中执行，且只有该工作线程返回后才刷新技能
  system-prompt 缓存，因此在线程启动后取消请求，安装会照常落盘却跳过缓存
  刷新，使运行时状态与持久化状态不一致，直到之后的刷新或重启。现在安装与
  缓存刷新是同一个由取消持有的操作，在取消传播之前先行排干，持久化状态与
  进程内技能缓存因此不会分叉。([#6408])

- **support-bundle：** 子进程诊断现在能在非 UTF-8 输出下存活。此前读取线程用
  平台默认编码解码命令输出，因此在 ASCII/GBK locale 下，一行 UTF-8 诊断会
  引发解码错误并留下空结果；严格解码会丢失含单个无效 UTF-8 字节的输出；继承
  的 ASCII `PYTHONIOENCODING` 会让 Python 辅助脚本在打印 doctor 的 Unicode
  状态符号时失败——bundle 恰好丢掉了它本要收集的诊断。现在命令的
  stdout/stderr 显式按 UTF-8 捕获，无效字节被替换且保留原始退出码；复制出的
  子进程环境设置 UTF-8 的 Python stdio，父环境不变；既有的脱敏、`cwd`、超时
  和命令缺失处理均保留。([#6391])

- **渠道：** 被取消的配置重载不会再发布过期的渠道配置。`ChannelService` 通过
  `asyncio.to_thread(self._load_channel_config, name)` 在事件循环之外重载
  提供方配置，而旧实现允许该工作线程自行改写 `self._config[name]`：如果在
  线程仍在读盘时重启被取消，每渠道生命周期锁已被释放但线程仍在继续，之后的
  `configure_channel()` 便可能在锁内发布更新的运行时配置，而被弃置的旧线程
  随后在锁外用过期的磁盘快照覆盖它。现在 `_load_channel_config()` 对共享状态
  只读，加载到的快照只在工作者汇回 `_restart_channel_locked()`、且每渠道
  生命周期锁仍被持有时才发布。([#6390])

- **微信：** 轮询状态的持久化现在在取消时也会被排干。长轮询游标在内存中推进，
  并由 `_poll_loop()` 经 `asyncio.to_thread(self._save_state)` 持久化；取消
  轮询任务只会取消等待者，因此已经启动的文件工作者可能在任务与渠道生命周期
  都已收尾后继续写入；令牌过期分支在重置游标之后对认证状态持久化也有同样的
  持有缺口。现在两处游标写入都经由仓库现有的取消安全 `await_drained()` 排干，
  过期认证路径复用现有的 `_save_auth_state_drained()` 辅助函数。([#6389])

- **记忆：** 无效和原始的助手工具调用现在被排除在记忆采集之外。DeerMem 与
  mem0 此前只过滤解析后的 `tool_calls`，但函数参数格式错误的真实 OpenAI 响应
  会变成一条 `tool_calls` 为空、`invalid_tool_calls` 非空的 `AIMessage`，于是
  其可见的规划文本——例如试图 `memory_add`、写下“I will save the nightly
  production deployment preference”的那段内容——被当作最终回复采入：DeerMem
  将其排入抽取队列，mem0 把它作为助手对话内容提交。现在两个后端都会略去带有
  非空 parsed、invalid 或 raw `tool_calls`、或 legacy `function_call` 意图的
  助手消息；空的调用视图仍是普通回复，用户输入、有效的澄清回答、上传处理以及
  既有的 user/agent/thread 范围不变。([#6379])

- **tool-output：** CSV/TSV 表格概要现在统计逻辑记录数，而不是物理行数。合法
  的带引号字段可以包含换行，而概要此前统计的是非空物理行，因此一张六条三列
  记录的表会被报告为十二个数据行。现在概要在既有的表格识别门槛之后，从完整
  输入统计非空逻辑记录，迭代 `csv.reader(..., strict=True)` 且不保留每条记录；
  无效或被截断的引号以及解析器字段上限失败会得到未确定的计数。识别样本、表头
  与行一致性检查、首行渲染、全空记录过滤、全局 CSV 字段上限、原始预览/恢复
  引用以及 5,000,000 字节输入护栏均保留。([#6369])

- **扩展：** 扩展操作失败时，现在通过临时文件加 `os.replace` 恢复
  `pyproject.toml`、`uv.lock` 以及必要时 `config.yaml`，被中断的回滚或失败的发布
  不再截断目标文件。恢复还会保留操作前捕获的权限位：此前 `mkstemp` 以其默认
  `0600` 模式发布，会去掉组或公共读权限。快照捕获现在从同一个打开文件读取字节
  和模式，恢复在发布前把该模式应用到临时文件；写入、`chmod` 或发布失败时，当前
  目标文件保持原样，临时文件被清理。([#6366])

- **智能体：** `ReadBeforeWriteMiddleware` 的读取标记现在绑定到执行读取的那个
  工具调用。Agent 工具可以返回携带自身结果和对其他消息更新的 LangGraph
  `Command`，而中间件此前不加区分地取最后一个 `ToolMessage`，于是一次失败或无
  内容的自定义 `read_file` 之后若紧跟一条成功的历史结果，当前文件哈希会被盖到
  那条无关结果上，后续写入无需成功的当前读取即可通过。现在标记只附加到所请求
  的 `tool_call_id`，直接结果与 Command 携带的结果一视同仁；找不到匹配时跳过
  检查，并发出带所请求路径与调用 ID 的调试诊断（不含工具内容、不做文件检查），
  而当前结果的成功/出错/无内容检查仍是权威判定。无关元数据、Command 状态与
  路由、调用方历史，以及既有的版本、加锁、鉴权、取消与 fail-open 策略均保持
  不变。([#6363])

- **模型：** Codex 函数工具现在保留调用方设置的 `strict` 值。此前
  `CodexChatModel` 在发送 Responses 请求前静默删除该字段，包装字典也会在
  `bind_tools` 中丢失它，抹掉了 OpenAI 函数调用指南所区分的显式 `strict: false`
  与省略之间的差别。现在无论直接调用还是经 `bind_tools`，包装、扁平与裸函数
  字典中的显式布尔值都会保留；缺失或为 `None` 的 strictness 视为未设置，为
  程序化填充的 null 保留提供方默认值。包装字典与转换后的 `BaseTool` schema 共用
  同一个转换器，调用方的 schema 与定义不会被改动，该契约已写入 README 与模型
  指南。([#6360])

- **扩展：** Gateway 关闭时现在会先排空已提交的扩展通知，再重置通知循环。工作
  线程提交的即发即忘观察记录在 `_pending_dispatches` 中跟踪，而关闭此前不加
  等待就清掉该集合，因此在所属 Gateway 生命周期开始拆除扩展资源之后，扩展代码
  仍可能继续运行。现在关闭会通过取消安全的 `await_drained()` 辅助函数等待挂起
  的 future 排空，然后再重置进程级的通知循环绑定。([#6357])

- **discord：** Discord 线程映射的持久化现在能在取消之下完整完成。频道到线程的
  映射此前用裸 `asyncio.to_thread(self._persist_thread_mappings)` 写入：线程创建
  后写一次，`stop()` 期间再写一次；取消所属协程只会取消等待方，已经启动的文件
  系统工作线程可能在关停或消息处理退栈后继续写入，而且第一次写入尚未结束时，
  被取消的关停还可以被重试。现在每一次异步映射写入（包括关停时的刷盘）都经由
  取消安全的 `await_drained()` 辅助函数排空。([#6356])

- **持久化：** PostgreSQL 启动恢复的重试路径现在在取消之下也会排空引擎释放。
  `init_engine()` 处理数据库缺失时会先建库，再在构建替代引擎之前释放第一个
  引擎，而重试路径上的这次释放此前仍是裸 `await _engine.dispose()`——取消发生在
  这一边界时，初始化器就可能被提前释放，而进程级引擎的释放尚未完成，尽管临时
  维护引擎与正常关闭早已排空。现在这次释放经由既有的 `await_drained()` 辅助
  函数执行。([#6349])

- **沙箱：** 沙箱提供方的直接释放现在在取消之下也会排空完成。两条拆除路径在无
  租约持有者可用时用裸 `asyncio.to_thread(provider.release, sandbox_id)` 直接
  释放提供方；取消所属协程只会取消等待方，已启动的工作线程可能在请求或执行
  持有者退栈后继续释放沙箱。`SandboxMiddleware._release_sandbox_async()` 中的
  直接释放与沙箱工具中的直接释放回滚，现在都经由既有的取消安全
  `await_drained()` 辅助函数排空。([#6348])

- **MCP：** 轮换式 OAuth refresh token 现在在工具发现与持久 MCP 任务调用之间
  共享。这两条路径此前各自解析一份部署配置副本，启用轮换时发现可能把 refresh
  token R0 换成 R1，而 Gateway 的调用方仍持有 R0，第一次任务提交在到达远端工具
  之前就以 `invalid_grant` 失败。启用 `task_toolsets` 的部署服务器现在持有一份
  私有运行时状态——缓存的 access token、轮换后的 refresh token 与跨事件循环的
  刷新锁——生命周期沿用现有的 Gateway 启动快照，发现、普通工具和持久的
  submit/status/cancel 调用都复用它，工具缓存重置之后也不例外。冻结配置检查
  保留：真正的连接或认证修改仍需重启，非任务连接仍可热加载。个人发现与个人
  持久调用方即使运行时服务器名冲突也保持与部署状态独立；共享仅限进程内——
  轮换后的凭据不会写入磁盘。([#6342])

- **模型：** Claude 提示缓存不再把缓存断点放在 thinking 块上。启用提示缓存时，
  `ClaudeChatModel` 此前把每条近期消息字典都当作断点候选，历史上的 `thinking`
  或 `redacted_thinking` 块可能带上 `cache_control`，这是 Anthropic 明令禁止的，
  会使下一次扩展思考或工具后续请求失效。现在最后四个断点只从符合条件的块中
  选取，排除两种 thinking 块类型，同时完整保留其内容、签名、脱敏数据与顺序；
  文本、图像/文档、工具与 system 缓存沿用现有策略和四断点上限，既有的清理仍在
  选取前移除过期标记。([#6339])

- **模型：** MindIE XML 工具调用解析现在保留 JSON 参数的原始转义。转义换行的
  兼容转换此前在 XML 工具调用提取之前就跑遍整个响应，因此形如
  `{"text":"line1\nline2"}` 的 JSON 参数可能以未转义的控制字符收场、退化为普通
  字符串，字面反斜杠也可能被静默改变。现在先提取工具调用，再解码剩余回复文本
  中的转义换行，JSON 与 Python 字面量参数按原始转义解析；字面 `\n` 的解码只对
  围栏代码块之外的非 JSON 原始字符串回退值保留（并修剪首尾空白），“有意字面
  转义”与“网关转义换行”之间无法消除的二义性已写入文档。原生工具调用、混合
  调用、不可解析的 XML 内容以及数值上溢/下溢保护均保持不变。([#6334])

- **技能：** 自定义技能的历史现在记录真正被覆盖的内容。`update_custom_skill` 与
  `rollback_custom_skill` 此前在安全扫描结束后立即于事件循环上捕获
  `prev_content`，却把写入放进排空后的持久化尾部执行，因此落在这段窗口内的并发
  修订——另一个管理员的 PUT，或智能体通过工具编辑技能，两者都是受支持的
  流程——在磁盘上被覆盖，却不在历史链中：后续回滚永远到不了那个修订，审计
  记录也不再反映磁盘上实际发生的事。编辑、删除与回滚现在共享一把变更锁，其
  临界区覆盖完整的读取 → `write_custom_skill` → `append_history` 序列（投影锁
  此前在 `write_custom_skill` 内获取、在追加历史前释放）。锁以解析出的属主用户
  存储根为键而非进程级：无关用户的变更不会排在某个用户缓慢的文件系统操作
  后面；即便每次请求与热加载配置构建都会新建存储对象，同一用户也始终只对应
  一把锁；被扫描器拦下的回滚分支留在临界区之外，因为它不覆盖任何内容；工作
  线程在自己的 `with` 块内完成加锁与解锁，调用方被取消也不会把锁卡在持有状态。
  状态码、取消排空行为与提示缓存刷新顺序均不变。([#6153])

- **MCP：** 池化的 stdio MCP 会话现在按属主域隔离。部署与个人 stdio 连接此前
  共用一个进程级会话池，键只有服务器名、线程范围和所属事件循环，因此一旦两个
  属主域并存，相同的运行时服务器名和范围就可能复用错误的会话，定向断连与
  服务器清理也没有属主命名空间来约束该淘汰哪个资源。现在活跃与在途的池标识
  都带有显式的 `deployment | personal` 域：个人 Agent 的 stdio 包装路由进个人
  域，持久任务的 submit/status/cancel 调用按持久化的 `connection_scope` 路由，
  定向的会话/服务器清理与断连淘汰都被限定在所请求的域内；thread/scope/global
  级拆除保持跨域，因为这些操作拥有整个线程或进程生命周期。部署调用的现有
  默认调用形态不变。([#6133])

- **中间件：** 外置工具输出的文件名现在从工具调用 id 派生。宿主机磁盘与沙箱
  两条外置路径共用 `_build_externalized_filename` 以保证命名一致，它此前忽略
  `tool_call_id`、追加随机 uuid，因此同一次调用每次都生成不同的文件，同一输出
  外置两次并不幂等。现在文件名来自调用 id（`bash-call_abc123.log`），并按工具
  名相同的方式净化——id 来自模型或提供方，不得携带分隔符或目录穿越成分，
  `../../etc/passwd` 这样的 `tool_call_id` 无法逃出输出目录。([#6107])

- **前端：** 冷恢复的 Agent 运行在无关历史读取失败时仍可远程取消。活动运行恢复
  此前对任何 SDK 错误都重试，因此一次缺少元数据的历史失败或来自其他运行的
  过期错误，可能让该标签页丢失所恢复线程与运行的取消指针。现在只有 SDK 错误
  元数据与被恢复的线程和运行精确匹配时才重试，不匹配的失败会保留取消目标，
  真正的 join 失败仍按有限次重试处理。([#6075])

- **模型：** MiniMax 的 `reasoning_content` 响应现在会被保留。MiniMax 可能在该
  字段返回推理内容，而适配器此前会丢弃它，完整响应与流式增量都不例外。现在
  该字段在两条路径上都得以保留；`reasoning_details` 优先级与内联 `<think>` 处理
  不变，仅含空白的流式增量也会保留，并覆盖了空字段回退。([#6071])

- **模型：** Claude 扩展思考预算现在按真实约束校验，不再拒绝合法请求。自动
  80% 思考预算可能低于 Anthropic 的 1024 token 下限，普通思考也要为回答留出
  空间，而“凡等于或超过输出上限的预算一律拒绝”挡住了带工具的合法手动
  interleaved 请求（`max_tokens=8192` 配 9000 token 预算）。interleaved 例外现在
  只适用于带工具、支持手动思考且实际启用
  `interleaved-thinking-2025-05-14` beta 的模型，整数下限与普通思考上限维持
  不变。复制的自动预算、null 视为未设置、严格整数校验与手动退出均不变，且
  校验只在 `auto_thinking_budget=True`（默认值）时生效。([#6060])

- **模型：** MindIE XML 工具参数现在解析 JSON 数值语法。带符号、小数与指数
  数字（`-3`、`3.14`、`1e-3`）此前保持为字符串，且数值加固会用
  `ast.literal_eval` 重试 JSON 转换失败，静默把嵌套的下溢数字变成零。现在数值
  语法会被识别，格式错误的数值字符串保持原样；当转换因浮点上溢、下溢或
  Python 整数位数上限而拒绝时，整个参数原样保留（包括嵌套的 JSON 列表和
  对象），Python 字面量回退只在 JSON 语法错误时运行，绝不在数值转换失败时
  运行。([#6030])

- **持久化：** 整数元数据过滤器匹配时不再因存储值溢出而失真。存储的 JSON
  元数据可以持有超出有符号 64 位过滤输入契约的整数，这些值会让本已合法的搜索
  出错或不可用：SQLite 把存储的 `2**63` 报告为 JSON 整数却提取成 SQL REAL，转成
  INTEGER 又被截到 `2**63 - 1`，因此搜索最大整数会返回无关线程（负边界有同样
  问题）；PostgreSQL 的 BIGINT 转换则抛出 `NumericValueOutOfRangeError`，哪怕
  过滤条件只是普通的 `42`，整个搜索也会失败。现在 SQLite 要求提取出原生 SQL
  整数再直接比较，PostgreSQL 把 JSON 整数文本与按字符串绑定的整数比较（零也
  覆盖 `-0` 写法），对任意存储数字都无需 BIGINT 或 NUMERIC 转换。整数过滤器仍
  排除小数与指数写法，溢出保证只覆盖整数过滤器——PostgreSQL 的浮点路径仍把
  存储的数字文本转换为 `DOUBLE PRECISION`。([#6000])

- **网关：** 纯时长 checkpoint 的分类不再依赖 Postgres 会丢弃的标记。时长写入器
  在自己的叶子 checkpoint 上盖 `metadata["writes"]["runtime_run_duration"]` 戳，
  memory 与 SQLite 都能原样往返，但 Postgres 保存器把元数据经 langgraph 的
  `get_serializable_checkpoint_metadata` 处理，行落库前 `writes` 就被弹出——因此
  在生产后端上每个时长叶子的 `is_duration_only_checkpoint` 都返回 false，而按
  仅元数据时长 checkpoint 过滤的读取路径（重放基线谱系遍历、重新生成的按时间
  回退、分支点扫描与重新生成历史过滤）会把时长叶子当作可寻址的对话状态，最坏
  情况下把更早一次运行的叶子当作重放基线交回，使对话回退到过期状态。分类器
  现在分两层：`writes` 键存在时以它为准，并按写入器精确匹配
  （`runtime_run_duration`、`runtime_interrupt_title`、渠道写入）；`writes` 缺失
  时回退到写入器幸存的戳记（`source == "update"` 加
  `run_durations`/`run_message_ids`）——这在读取路径上可以接受，因为每个带戳
  叶子要么逐字复制父级消息，要么恢复某个祖先的精确消息状态。
  `enforce_thread_retention` 会删除数据，并传入 `stamp_fallback=False`，因此它只
  通过父形状检查扩大该类别，绝不会扫到盖了继承戳记的标题或提升了
  `channel_versions` 的回滚叶子。([#5988])

- **社区工具：** Jina 网页抓取现在跟随 API 重定向。`httpx.AsyncClient` 默认
  `follow_redirects=False`，因此 Jina API 的临时重定向会以
  `Error: Jina API returned status 307` 的形式出现，而不是返回抓取到的页面。
  现在 Jina 请求会跟随重定向，同时保留现有的代理、环境与超时设置，临时重定向
  以 POST 方法原样到达目标。([#5808])

- **渠道：** IM 会话在多个 Gateway 副本之间现在会保留同一条 DeerFlow 线程。`ChannelManager` 此前把聊天到线程的绑定
  （`channel_name:chat_id[:topic_id]` → `thread_id`）保存在进程私有的 JSON 文件 `channels/store.json` 中，启动时读取一次、
  每次变更整体重写，因此在多个 Gateway 实例下，一个实例上创建的绑定对其他实例不可见——同一聊天的下一条消息若落到
  另一个实例，就会新开第二条线程——并发写入还会互相覆盖文件。现在只要 `database.backend` 是 `sqlite` 或 `postgres`，
  绑定就保存在共享的 `channel_thread_bindings` 表中（迁移 `0038_channel_thread_bindings`）；`memory` 后端继续使用 JSON
  文件。升级后的首次启动会把已有的 `store.json` 一次性导入空表（`INSERT … ON CONFLICT DO NOTHING`，因此两个副本同时
  导入也不会产生重复绑定），并将文件重命名为 `store.json.migrated`；表非空时保持该文件不动；键组成部分超出表列宽度
  的条目会被跳过并计数，不会让整个导入失败。存储 API 为异步，数据库永远不会阻塞 Gateway 事件循环；飞书的同步 lark
  回调以短暂的有限等待把查询桥接到该循环，数据库未及时应答的查询会在 Gateway 循环上重试（至多 30 秒，之后丢弃消息
  并记录警告），而不是因缺少映射被路由到新线程；这类延迟消息会占用有限入站队列（`channels.inbound_queue_maxsize`）
  的一个槽位，因此数据库中断不会让积压增长，无法入队的消息会被丢弃并记录警告。([#6558])

- **运行时：** JSONL 事件存储在末行写坏后不再丢失事件。写入中途被打断会让文件缺少结尾换行，下一次追加会接在残缺记录后面，
  两者合成一行无法解析；被截断的多字节字符还会让整个文件解码失败，所有完好记录都读不出来，序号恢复也随之失效。现在追加前
  若文件末尾不是换行会先补一个分隔符，读取时逐个物理行单独解码、只跳过损坏的那一行，批量追加失败时仍会截回原始大小。
  ([#6520])

- **渠道：** 在启用 Gateway 认证（默认配置）时，从 IM 渠道发送的 `/goal <目标>` 和
  `/goal clear` 恢复正常。此前这两个写请求只携带内部认证令牌，而 Gateway 的 CSRF 检查不会
  豁免内部认证，因此返回 403，渠道回复“Failed to set goal.”或“Failed to clear goal.”。
  现在它们会发送与渠道 SDK 客户端相同的 CSRF Cookie 和请求头。`/goal` 状态查询不受影响。([#6537])

- **认证：** 在 Docker 部署中，某个客户端输错 5 次密码不会再让所有用户 5 分钟内无法登录。登录失败按客户端 IP 计数，而 Gateway
  只在 TCP peer 属于 `AUTH_TRUSTED_PROXIES` 时信任 `X-Real-IP`，compose 文件却从未设置该变量；所有浏览器请求都经由 `nginx`
  容器到达 Gateway，因此所有登录共用 nginx 的地址和同一个锁定。现在 `AUTH_TRUSTED_PROXIES` 也接受主机名，在事件循环外解析并
  缓存 10 秒（包括解析失败），两个 compose 文件默认将其设为内置的 `nginx` 服务。nginx 在每个转发到 Gateway 的路由上都用
  `$remote_addr` 覆盖 `X-Real-IP`，客户端无法自选地址。`.env` 中设置的 `AUTH_TRUSTED_PROXIES` 仍然优先，`make docker-start` 也是如此：它现在会像代理变量一样导出该值供 Compose 插值。位于其他反向代理之后的
  部署还需要为该代理配置 nginx 的 `real_ip` 模块，详见 `.env.example`。([#6519])

- **调度器：** 在一次性任务的执行时间之前点击“立即运行一次”，不会再取消原定的执行。此前这次试运行被当作任务本身的
  执行：任务被标记为 `running`，试运行结束后又按其结果把任务终结为 `completed`、`failed` 或 `cancelled`。轮询器只认领
  `enabled` 的任务，因此到了 `run_at` 也不会执行，尽管 `next_run_at` 仍显示该时间。现在在执行时间之前启动的试运行
  不会改变任务的状态和 `next_run_at`，与周期任务的试运行一致，其结果只记录在试运行自己的运行记录上。执行时间已过之后
  的试运行仍算作任务本身的执行。若试运行的启动记录在轮询器认领已到期的任务之后才写入，也不会再清除该认领的租约；此前这会让
  该认领的入队失败，任务停留在 `running` 且没有任何待执行的运行。([#6512])

- **认证：** 登录锁定现在按客户端 IP 在所有 Gateway 副本间只计一次。`POST /api/v1/auth/login/local` 此前把失败计数
  存在进程私有的字典里，因此同一个负载均衡器后挂 N 个副本时，攻击者能获得 N × `max_login_attempts` 次尝试机会，
  一个副本上的锁定对其他副本不可见。该计数现在由 `LoginThrottleStore` 管理：新增的 `auth.local.throttle_storage`
  选择器（默认 `auto`）在 `database.backend` 为 `sqlite` 或 `postgres` 时把计数保存在共享的 `login_throttle` 表中
  （迁移 `0035_login_throttle`），没有可共享的数据库时（`memory` 数据库，或已配置但引擎未初始化的数据库）回退到
  进程内计数并记录警告；`memory` 强制沿用历史上的进程内行为；`db` 强制使用表，配置的数据库引擎不可用时拒绝启动。
  Gateway 在启动时、紧随持久化引擎之后解析一次该存储；独立应用则在第一次限流调用时解析。失败通过一次原子 upsert
  计数，同时保留生效中锁定的开始时间与已提交时长（判定措辞是“锁定开始后 N 秒”，而非“最后一次尝试之后”）；锁定
  期间策略变化时仍以锁定时提交的时长为准；登录成功会清除该 IP 在所有位置的计数；已生效的锁定与空闲计数按有界
  批次清扫；声明了多实例部署却仍使用 `memory` 的安装会在启动时记录警告。登录端点的状态码和消息不变；
  `max_login_attempts` 与 `lockout_seconds` 仍为实时读取。`config_version` 现为 57。([#6501])

- **记忆：** DeerMem 派生的 SQLite FTS5 检索索引现在可以放在记忆根目录之外，Gateway 实例也能看到其他实例写入的事实。
  此前每个用户的索引是 `{storage_path}/.retrieval` 处一个 WAL 模式的 SQLite 数据库，多个共享同一 home 卷的 Gateway Pod
  会经网络文件系统打开同一个 WAL 文件，而 SQLite 不支持这种用法；每个 Pod 启动都会在其他 Pod 仍在使用时清空并重新
  填充共享索引，一个 Pod 的损坏恢复会删掉其他 Pod 仍打开的文件，而同伴写入新事实之后，Pod 仍继续提供自己那份旧
  副本。新增的 `memory.backend_config.retrieval_index_path` 可把索引目录放到别处（留空保持现有位置；相对路径基于
  `storage_path` 解析），启动重建与损坏恢复只触及该本地索引；搜索现在会对自本进程上次索引以来 `memory.json` 修订号
  发生变化的作用域重新同步，因此同伴的事实会出现在下一次搜索中，而本实例自己的写入不会触发重建。声明了多实例
  部署（`deployment.multi_instance: true` / `DEER_FLOW_MULTI_INSTANCE=1`）却仍把索引放在 `storage_path` 内的安装会在
  启动时记录警告。Helm chart 现在把 Pod 本地的 `emptyDir` 挂载到 `/var/lib/deerflow/memory-index`，将该配置项指向它，
  并删除了 Gateway 每次启动都会丢弃并警告的遗留 `memory.storage_path: memory.json` 一行。`config_version` 现为 56。
  ([#6494])

- **技能：** `/技能名` 激活现在在模型调用重试时不再丢失。此前激活在调用模型之前就被标记为已完成，因此调用失败
  （限流、过载、超时）或返回空响应而重试时，重试请求不再包含 `SKILL.md` 正文，而该技能的工具限制仍然生效。现在重试
  会携带与首次尝试相同的激活内容，不会重新读取技能或重复记录激活，重试得到的响应也保留技能使用记录。([#6506])

- **技能：** 通过一个 Gateway 副本做出的技能变更，现在会进入其他所有副本系统提示词中的技能列表。`SkillStorage` 每次
  调用都会重新扫描磁盘，但提示词层按进程缓存已启用技能列表和渲染好的 `<skill_system>` 段落，而安装、编辑、删除、
  回滚或启停技能（以及 `POST /api/skills/reload`）只刷新处理该请求的进程，因此在多个 uvicorn worker 或多个共享同一
  home 卷的 Pod 下，其他副本会一直提供旧技能列表，直到各自重启。现在上述每一种变更还会在共享的
  `extensions_config.json` 旁发布 `.extensions_config.json.skills-cache-reset.json`，使用与配置文件相同的原子替换和
  跨进程锁；每次返回缓存条目前至多每秒一次地比对该标记的签名；只针对某个用户自定义技能的标记只会让该用户的
  条目失效。`/api/skills/reload` 在标记写入成功时报告 `scope: shared_config`，在无法解析 extensions 配置路径时报告
  `scope: process`，运维者不再需要在每个 Pod 或 worker 上单独调用。MCP 缓存重置的标记现在与它共用同一个
  `deerflow.config.shared_reset_marker` 辅助函数。([#6495])

- **持久化：** `scripts/migrate_user_isolation.py` 现在会把每个 legacy 线程移动到其所属用户下。此前脚本在
  `{base_dir}/deer-flow.db` 中查找线程归属，而 DeerFlow 从不创建这个文件（数据库是 `{sqlite_dir}/deerflow.db`
  或 PostgreSQL），因此归属映射始终为空，所有 legacy 线程都被移到 `users/default/`。现在归属从 `config.yaml`
  所配置数据库的 `threads_meta` 表读取；若存在 legacy 线程但无法读取该表，脚本会在移动任何数据前退出。对于
  从未记录过线程归属的安装，可传 `--allow-missing-thread-owners`，此时所有 legacy 线程归入 `default`。
  已运行过旧脚本的安装可按 `docker/provisioner/README.md` 中的步骤恢复线程。([#6450])

- **沙箱：** e2b 沙箱中失败的命令现在会保留输出和退出码。e2b SDK 在退出码非零时抛出
  `CommandExitException`，而不是返回结果，因此 `E2BSandbox.execute_command` 返回的是
  `Error: Command exited with code N and error: ...`：stdout 被丢弃，`Exit Code: N`
  标记从未追加，`_bash_evidence_status` 退回到报告 `success` 的 `deerflow_tool_meta`，
  失败的 `pytest` 可能满足 `tests_passed` 验收条件。该异常本身带有命令的 stdout、stderr
  与退出码，现在会按返回结果的方式格式化。stderr 中恰好包含 "sandbox not found" 的失败命令
  也不再把沙箱标记为已回收。e2b 的 `list_dir` 也会处理同一异常：目录不存在时抛出
  `FileNotFoundError`，超过 500 条被截断（SIGPIPE 141）的列表会正常返回，不再以 `OSError` 失败。([#6441])

- **上传：** Gateway 启动时对孤立的 `.upload-*.part` 暂存文件的清扫现在会跳过 24 小时内的新文件。此前清扫会删除找到的
  每一个暂存文件，这对单个 Gateway 没问题，但对共享同一 home 卷的多个副本不成立：滚动更新期间启动的副本会删掉另一个
  副本仍在写入的上传的暂存文件，该上传随后在原子提交时失败。分块写入会刷新暂存文件的 mtime，因此进行中的上传始终
  比该阈值年轻；崩溃残留则由 24 小时之后的第一次启动回收，与项目文档暂存已在使用的防护一致。已经与已发布上传共享
  inode 的暂存文件（原子链接与删除暂存名之间发生崩溃所致）在下次启动时仍会被无条件回收，以免该目标文件在下次替换时
  无法通过多链接安全检查。([#6445])

- **网关：** Redis 流桥接不可达时，`GET /health/ready` 现在会报告未就绪。桥接的 Redis 客户端是惰性连接的，此前没有任何
  逻辑去 ping 它，因此 Redis 宕机的 Gateway 照常启动，对 Kubernetes 就绪探针和 Compose healthcheck 都回答 `200 ready`，
  并继续接收流量，而每次运行的首个发布都在失败；在多实例门槛已把 Redis 桥接设为必需之后，这样的副本完全无法对外
  提供服务。`StreamBridge` 新增 `ping()`；响应体新增 `stream_bridge` 判定（内存桥接为 `not_configured`），不可达时端点
  翻转为 503；另新增仅报告、不影响状态码的 `provisioner` 判定，来自沙箱 provisioner 自己的 `/health`（设置了
  `sandbox.provisioner_url` 时），由于所有副本共享同一个 provisioner，它永远不会改变状态码。现在只有超出端点时限的
  探测才会被标记为不可达，公开探测的门闩改为每种探测一把锁。([#6447])

- **前端：** 附件上传失败后重试发送时，现在会保留原先附带的上下文。输入框此前在发送开始时（附件上传之前）就清除了
  引用、对话引用、已暂存的项目文件和已保存的草稿，因此上传失败后文字和文件虽仍在，重试发送却缺少这些上下文。
  现在这些一次性状态只在发送真正派发（上传完成）后才清除；若上传完成时用户已切换对话或离开页面，只清除该次发送
  携带的已保存草稿和暂存文件，保留此后保存的草稿或附加的文档。([#6412])

- **客户端：** `DeerFlowClient.list_threads(limit)` 现在限制的是线程数而不是检查点数。此前 `limit` 被传给跨所有线程的
  检查点扫描，而一轮对话会写入多个检查点，因此一个较长的对话就会占满上限：TUI 线程选择器和 `--resume <标题>` 只能看到
  最近一两个线程，较早线程的标题无法解析。现在 SQLite 和 Postgres 通过检查点索引列出线程，每个返回的线程只加载首个和最新
  检查点；Gateway 分支也会列出，排序按检查点写入顺序，因此仅写入目标也算作活动。新增的 `sort_by="updated_at"` 选项让
  `--continue` 继续恢复最近活跃的线程；默认顺序仍为按创建时间从新到旧。([#6426])

- **客户端：** TUI 和内嵌 `DeerFlowClient` 在 SQLite 和 Postgres 检查点后端上现在可以正常使用目标（goal）。这两种
  同步检查点保存器定义了异步方法，但调用时会抛出 `NotImplementedError`，而目标读写只要异步方法存在就会调用它，因此
  `/goal` 只会显示 "Could not set goal."，`get_goal`/`set_goal`/`clear_goal` 则直接抛出异常。现在目标读写在这类保存器上
  会改用同步方法。Web UI 不受影响。([#6448])

- **community：** Browserless 的 `web_fetch` 提供方现在可以通过认证。此前它把配置的令牌放在 `/content` 请求的 JSON 正文里，
  而 Browserless 只从 `token` 查询参数或 `Authorization` 请求头读取令牌，并在读取正文之前完成校验。按照配置指南设置
  `BROWSERLESS_TOKEN` 后，每次 `web_fetch` 都返回 `Browserless HTTP 401`（对未设置 `TOKEN` 启动的实例则因正文模式拒绝
  未知字段而返回 HTTP 400），而使用同一令牌的 `web_capture` 正常工作。现在两个工具都以查询参数发送令牌。([#6484])

- **mcp：** 配置了 `task_toolsets` 的 MCP 服务器在工具发现时无法连接或超时，不再导致所有 MCP 工具丢失。此前发现阶段以空
  工具列表跳过失败的服务器，随后任务工具集检查把它的 submit、status、cancel 工具报告为缺失，抛出的错误连同所有正常服务器
  的工具一起丢弃；由于缓存从未发布，每次构建智能体都会重新发现全部服务器，重启 stdio 服务器并重新请求 OAuth 令牌。现在发现
  失败的服务器与其他失败服务器一样被跳过；已应答但缺少所配置工具的服务器仍按配置错误处理。([#6481])

- **前端：** 侧边对话发送失败时不再清空输入框。侧边对话的提交处理在弹出错误提示后仍以成功返回，输入框据此视为成功，
  因此在创建侧边对话或上传附件失败时，已输入的文字和附件都会丢失；发往新侧边对话的第一条消息也会在排队时（实际发送前）
  就被清空。现在提交处理会在提示后抛出错误，排队的首条发送也以其自身结果完成提交，因此草稿会保留以便重试，只有消息
  实际发出后才会清空。([#6407])

- **沙箱：** AIO 沙箱在凭据放置与容器复用上不再信任未经验证的状态。provisioner 能力探测失败不再被解读为“broker 关闭”
  （此前会在负缓存 TTL 期间把明文 lark 凭据目录 bind-mount 进无 broker 的 Pod）；broker 模式按 Pod 依据 provisioner 的
  原子观测加以证实；lark 供应配置冲突会携带能力刷新标记，使部署变更在下一次 acquire 时自愈；隐式 shell 结局不明确的
  容器由持久化的隔离区（`{DEER_FLOW_HOME}/sandbox-quarantine`）在热复用、重新发现与重启之间设防，按既有的所有权与
  拆除围栏回收，其记录只有在确认容器确实不存在之后才退役。([#6436])

- **前端：** 刷新页面后的首次重连失败时，现在会在同一标签页中重试。SDK 只根据标签页的
  `lg:stream` 指针重连一次，出错时保留该指针；而活动运行恢复会跳过指针匹配的运行，
  因此实时流在再次刷新前一直无法恢复。现在该重连失败时（包括流中途断开），恢复逻辑会释放指针；
  若服务端仍报告该运行处于活动状态，则按现有的有限重试（立即一次，随后 1s、2s）重新加入。
  提交失败的运行行为不变。([#6400])

- **渠道：** 在 IM 渠道会话的运行尚未结束时从网页打开它，用户消息不再显示两次。渠道运行输入此前不带消息 id，
  Gateway 在运行记录中按原样保存无 id 的消息，而检查点中的副本会被分配新的 uuid；网页客户端重连时按 id
  合并这两份副本，因此在运行结束前两条都会显示。现在渠道发送的人类消息自带 id，两份副本共享同一 id。([#6401])

- **部署：** 在全新检出的仓库上，`make up`、`make down` 与 `make prod-logs` 
  不再因 `env file .../.env not found` 而中止。`.env` 与
  `frontend/.env` 已被 gitignore，`make up` 也不会创建它们，但生产 compose 文件此前要求两者都存在。
  现在其 `env_file` 条目与开发 compose 文件一样为可选：文件存在时加载，不存在时跳过。此写法需要
  Docker Compose 2.24 或更高版本，即 README 已注明的最低版本。([#6370])

- **记忆：** 安装 jieba（`memory-zh` 扩展）时，DeerMem 相关度排序不再把标点计为查询词。
  `tokenize()` 只过滤了 `jieba.cut` 输出中的空白，而 jieba 会把 `，`、`。`、`,`、`!`
  切成独立 token，因此同样含逗号的查询与无关事实也会得到非零分，近似去重的相似度被抬高，
  标点还会在后续查询词之前耗尽 128 个 token 的预算。现在不含字母或数字的 token 会被丢弃，
  与无 jieba 的回退分词及 FTS5 查询过滤保持一致。([#6388])

- **网关：** 经过会压缩响应的代理时，运行流现在会逐帧到达。所有 SSE 响应
  （`POST /api/threads/{id}/runs/stream`、`GET .../join`、
  `GET`/`POST .../runs/{run_id}/stream` 与 `POST /api/runs/stream`）改由同一个
  辅助函数发送 `Cache-Control: no-cache, no-transform`，不再只是 `no-cache`。
  因此会压缩响应的代理（例如不经 nginx、直接 `pnpm start` 时的 Next.js 改写代理）
  不再先缓冲整段流、再成批送出。`X-Accel-Buffering: no` 与 `Content-Location`
  保持不变，使用 nginx 的部署不受影响。([#6393])

- **配置：** 共享同一份 `extensions_config.json` 的每个 Gateway 进程，现在都能看到其他进程做出的 MCP 与技能变更。此前
  解析结果按进程只缓存一次，只有处理写入的进程会重新加载，因此在多个 uvicorn worker、或共享卷上的多个 Pod 之下，
  其他进程一直沿用启动时的副本：智能体可用的 MCP 服务器，以及更重要的、由文件系统 MCP 服务器推导出的 local-bash
  绝对路径 allowlist，在各副本之间并不一致，直到每个进程重启。`get_extensions_config()` 现在每次读取都会按文件的路径
  与内容签名重新校验缓存实例，与 `get_app_config()` 对 `config.yaml` 的做法一致，缓存 `AppConfig` 的 `extensions` 快照
  也随之更新。截断或无效的修订（例如 bind-mounted 文件上非原子覆盖回退进行到一半时）会保留上一个配置并只记录一次
  日志；启动时遇到损坏的文件仍然会明确报错失败。([#6386])

- **中间件：** 工具输出预算不再让子智能体证据丢失失败的 shell 退出码。长度介于
  `externalize_min_chars`（12,000）与沙箱上限（20,000）之间的 bash 结果会被替换为
  以 `Access:` 页脚结尾的预览，结尾的 `Exit Code: N` 不再位于最后，
  `_bash_evidence_status` 退回到报告 `success` 的 `deerflow_tool_meta`，输出里仍写着
  `12 passed` 的失败 `pytest` 可能满足 `tests_passed` 验收条件。现在
  `ToolOutputBudgetMiddleware` 会在预览之后重新追加原始结尾的 `Exit Code: N` /
  `Command exited with code N`；存储不可用时的回退截断也像沙箱截断一样，从
  `fallback_max_chars` 预算中为它预留位置。仅影响 `bash` 与 `bash_tool` 的结果，
  落盘的完整输出保持不变。([#6354])

- **make：** `make clean` 现在会说明它删除的内容，并拒绝在运行中的 Docker Gateway 下执行。`make help`
  此前称其清理"临时文件"，但它实际删除 `backend/.deer-flow`：本地数据库、用户、线程、上传、记忆和密钥。
  两套 Docker 栈都把该目录挂载进 `deer-flow-gateway` 容器，而 `make stop` 不会停止它，因此数据可能在
  Gateway 运行时被删除。现在帮助文本和删除前的提示会写明该目录；当该容器仍在运行时，`make clean`
  会在停止任何服务之前退出，并提示先执行 `make down` 或 `make docker-stop`。([#6351])

- **TUI：** 新的提示不再与同一会话中被中断的运行发生竞争。按下 `Ctrl+C` 后，该运行的工作线程会
  一直执行到当前步骤返回，因此正在进行的工具调用（例如耗时较长的 shell 命令）仍会完成并写入检查点，
  而下一条提示已在同一线程上运行；最后写入检查点的运行会成为会话历史，新的一轮可能因此悄然消失。
  现在在被中断的工作线程返回之前，在该会话中发送提示会显示提示信息而不会启动第二个运行；
  其他会话仍可通过 `/new` 和 `/resume` 使用。([#6350])

- **Helm：** 默认的 Helm 安装现在又能创建沙箱了。chart 启用沙箱 provisioner 并把 `config.sandbox.provisioner_url` 指向
  它，但没有任何环节渲染 `PROVISIONER_API_KEY`：provisioner Deployment 没有该环境变量，`<release>-app` Secret 没有该
  键，内嵌配置也没有 `provisioner_api_key`。自 provisioner 开始强制要求该密钥（#4116）以来，只要密钥为空或不匹配，其
  `verify_api_key` 中间件就会对每个 `/api/*` 请求回答 401，因此每一次沙箱创建都会失败。现在 app Secret 会生成一次该
  密钥，并像其他 app 密钥一样在升级时保留；gateway 与 provisioner Pod 都从这一个 Secret 读取（`provisioner.enabled` 为
  true 时，用户自管的 `existingAppSecret` 必须携带该键）；默认 `config` 设置 `sandbox.provisioner_api_key:
  $PROVISIONER_API_KEY`，chart README 的配置示例现在也保留了这一行。`provisioner.enabled: false` 时，gateway 使用运维者
  通过 `secrets` 或 `existingSecret` 提供的密钥（外部 provisioner）；否则其启动命令把该变量默认为空字符串，因此即使用户
  自管的 provider Secret 只包含模型密钥，默认 `config` 也能加载，gateway 照常启动。docker-compose 不受影响：它从 `.env`
  读取该密钥。([#6365])

- **沙箱：** 启用 host bash 时，本地沙箱不再把线程固定在上一个受限 Agent 的技能视图上。
  该视图只在 host bash 关闭时维护，但 `LocalSandboxProvider` 只要它存在就会挂载，导致该线程之后
  不受限的运行仍沿用旧的 allowlist，读不到 `/mnt/skills` 下其他已启用或新增的技能。现在这些运行
  使用共享技能视图；线程视图会保留，并在关闭 host bash 后重新生效。([#6344])

- **沙箱：** 本地沙箱不再改写换行符。`read_file` 此前把 CRLF 转成 LF，导致
  `str_replace` 编辑 CRLF 文件后整份文件都变成 LF，且读后写校验无法察觉仅改动换行符的
  变更；在 Windows 上 `write_file` 会把 LF 内容写成 CRLF，使 `bash run.sh` 等脚本失败。
  现在本地读写与远程沙箱一致，按原样保留换行符；当文件使用 CRLF 时，`str_replace` 会把
  以 `\n` 书写的 `old_str`/`new_str` 转为 CRLF，远程沙箱上的多行编辑也因此能匹配 CRLF 文件。
  本地 `grep` 与 `read_file` 一样只在 `\n` 处断行，即使文件含有单独的 `\r`，命中的行号也与按行号范围读取的结果一致。
  同样在 Windows 上，保存到 `outputs/.tool-results/` 的超长工具输出此前也被写成 CRLF，与其 blob
  引用不再一致，未配置 blob 存储时会在下一次模型调用时被删除；现在按原样逐字节写入。([#6343])

- **技能：** 编辑自定义技能时，不再在事件循环上执行文件系统操作。
  `PUT /api/skills/custom/{name}` 此前在事件循环上构建用户级技能存储、探测自定义、
  内置、旧版共享与集成目录、把草稿写入临时目录以校验 frontmatter，并读取将被替换的
  内容；只有最后的写入与历史追加已移出事件循环。现在这些步骤都在工作线程中执行，
  与回滚路由一致。自定义技能的删除与归档安装路由，以及智能体的 `skill_manage`
  工具（其存储查找每次调用都会 stat `config.yaml`）也改为在工作线程中构建存储。([#6332])

- **网关：** 知识检索目录加载自定义 Agent 配置时不再阻塞网关事件循环。
  `GET /api/knowledge/retrieval-catalog/datasets` 与 `.../datasets/{id}/documents`
  此前在事件循环上通过同步 Agent 存储读取 Agent：`file` 后端为文件 IO，`db` 后端
  为一次同步 SQLAlchemy 往返，磁盘或数据库变慢时会拖住所有其他请求。现在与其他
  读取 Agent 配置的网关路由一样，在 `asyncio.to_thread` 中加载；响应内容以及未知
  Agent 返回的 404 保持不变。([#6313])

- **网关：** 删除工作区较大的线程时，移除文件期间不再冻结 Gateway 的其他所有请求。
  `DELETE /api/threads/{id}` 此前在事件循环上对线程目录执行 `shutil.rmtree`，
  因此其他请求与进行中的 SSE 流都要等到整棵目录树删除完毕（本地 SSD 上 20,000 个
  小文件约 0.7 秒，挂载卷上更久）。现在移除在文件 IO 线程池中执行；请求被取消时，
  线程预留会保持到移除完成，因此文件仍在删除的线程上不会启动新的运行。([#6319])

- **沙箱：** 中风险审计警告不再让子智能体证据丢失失败的 shell 退出码。
  `SandboxAuditMiddleware` 原先把警告追加在结尾的 `Exit Code: N` 标记之后，并只用
  四个字段重建 `ToolMessage`，导致 `_bash_evidence_status` 找不到标记，退回到报告
  `success` 的 `deerflow_tool_meta`，失败的 `sudo pytest -q` 可能满足 `tests_passed`
  验收条件。现在警告插在结尾的 `Exit Code: N` 或 `Command exited with code N`
  之前，整段只有 `Command exited with code N` 的输出保持原样，结果保留
  `deerflow_tool_meta`、`artifact` 与 `id`。([#6307])

- **部署：** Helm chart 与 docker-compose 不再自带多副本陷阱。chart 的默认 `config` 启用 `run_ownership.heartbeat_enabled`
  和 `run_events.backend: db`（这样启动中的 Pod 只会认领属主确实已消失的运行，消息历史跨 Pod 共享）；按 `gateway.replicas`
  或显式的 `gateway.multiInstance` 为 Gateway 的启动门槛导出 `DEER_FLOW_MULTI_INSTANCE`（用 `kubectl scale` 或 HPA 扩容前
  先设置它，chart 看不到这类扩容）；生成并注入共享的 `AUTH_JWT_SECRET`（此前每个 Pod 各自的 `.jwt_secret` 文件会让用户
  在副本之间被登出；gateway 为多实例时该密钥为必需，避免并发启动的 Pod 竞相写入不同的密钥）；声明先扩后缩的滚动
  策略；为多实例 gateway 渲染 `PodDisruptionBudget`；并在 90 秒终止宽限期内约束 uvicorn 的优雅关闭
  （`gateway.uvicornGracefulShutdownSeconds`，10 秒；`0` 会被遵守），空闲 SSE 流不会再把记忆落盘拖进 SIGKILL。
  `existingAppSecret` 现在被所有消费者遵守（gateway 和 frontend 此前一直引用并未渲染的生成版 `<release>-app` Secret，
  导致 Pod 根本无法启动）。两个 compose 文件也绑定同样的 uvicorn 超时并设置 `stop_grace_period: 90s`（Docker 默认的
  10 秒会打断 30 秒的记忆落盘；把每个有界拆除钩子都算上，lifespan 的最坏情况约 61 秒，测试会直接从 Gateway 读取这些
  界限）。chart README 与 compose 注释不再引用早已关闭的 issue #3948 作为保持单副本的理由，改为列出真正仍需单实例的
  部分（IM 渠道、微信扫码登录、浏览器工具）。升级早于 `AUTH_JWT_SECRET` 的发布版本会生成新密钥，并把所有浏览器会话
  登出一次；chart README 说明了如何先把旧密钥写入 Secret 以保留会话。([#6347])

- **部署：** Helm chart 不再把沙箱 provisioner 钉在单个 Pod 上。`provisioner.replicas`（默认 1，不变）设置副本数，
  provisioner Deployment 采用与 gateway 相同的先扩后缩滚动策略（`maxSurge: 1`、`maxUnavailable: 0`），并在
  `provisioner.replicas > 1` 时渲染 `PodDisruptionBudget`（`provisioner.podDisruptionBudget`，`minAvailable: 1`），因此
  多副本 gateway 部署不会再因为唯一的 provisioner Pod 重启或节点被抽干而丢失沙箱创建能力。provisioner 本身无需改动：
  带标签的沙箱 Pod 和 Service 就是它唯一的注册表，每个处理器都从 API server 回读，create 也已能容忍并发创建者产生的
  `409 AlreadyExists`。chart README 与 provisioner README 记录了副本数所依赖的前提，以及单副本时永远不会渲染该预算的
  事实。两个预算的 `minAvailable` 都经由同一个辅助函数渲染：它会保留 `"50%"` 这类百分比（此前直接做 `int` 强转——既有
  的 gateway 预算同样如此——会悄悄把它变成 `0`，一个什么都保护不了的预算），并对 `0`、`"0%"` 及其他不支持的值让渲染
  失败，报错信息中会指出对应的 values 键。([#6543])

- **持久化：** 另一个实例正在执行 PostgreSQL 模式迁移时，第二个 Gateway 实例不再
  因 `TimeoutError` 启动失败。引导期 advisory lock 此前在应用引擎上以阻塞的
  `pg_advisory_lock` 获取，而该引擎的 asyncpg `database.command_timeout`（默认
  30 秒）同样作用于这条语句，因此任何超过该时限的迁移都会让等待中的实例中止。
  现在获取改为轮询非阻塞的 `pg_try_advisory_lock`：等待时长与持锁方的迁移一致，
  每次尝试仍受 `command_timeout` 约束，等待只记录一次日志。([#6306])

- **项目：** 在 SQLite 上首次读取书架文档时，文档转换期间不再阻塞所有其他数据库
  写入。此前懒转换在 `BEGIN IMMEDIATE` 事务内运行 pymupdf/markitdown，以便与移入
  回收站和彻底删除串行化发布；而 SQLite 的这把锁作用于整个数据库，运行状态、线程
  元数据与调度器的写入都要等待整个转换完成，超过 30 秒即报 `database is locked`。
  现在转换在任何事务之外写入 `.staging/`，只在重新校验文档行并原子重命名输出时
  持锁，期间被移入回收站或彻底删除的文档仍不会发布任何内容。同一文档的并发首次读取
  共享一次转换，不再各自占用文件 IO 工作线程。([#6305])

- **网关：** 单次运行的读取现在能返回 IM 渠道所有者的数据。`start_run` 用原始
  受信所有者 ID（例如 `feishu:owner-777`）标记运行行与运行事件，但多个运行级路由
  按内部调用方规范化后的 ID 过滤，因此在 SQL 存储上，只要所有者 ID 含有
  `[A-Za-z0-9_-]` 以外的字符就匹配不到任何数据：
  `GET /api/threads/{id}/runs/{rid}/messages` 与 `/events` 返回空列表，
  `/workspace-changes` 报告没有变更，`/artifacts/archive` 返回 404，重新生成的
  源运行查找退回兜底路径或返回 409。这些读取现在使用与线程消息路由（#5448）相同
  的数据身份，所有事件存储的 `list_messages_by_run()` 都接受 `user_id`。浏览器与
  API 会话仍保留按用户过滤。([#6282])

- **运行时：** 多 worker 部署中已成功结束的运行，不会再在其 worker 仍在收尾时被
  当作孤儿运行回收为 `error`。配置了事件存储时，worker 先在内存中记录终态，直到
  journal 刷新、交付回执、工作区扫描与时长 checkpoint 写入完成后才写入运行存储。
  此前租约续期会跳过本地状态已是终态的运行，收尾一旦超过租约加宽限期（默认约
  30–40 秒），其他 worker 或本 worker 自己的回收器就会接管这条仍处于活动状态的
  记录。心跳现在会持续续期直到这次延迟写入被执行，若期间被其他 worker 接管则隔离
  本地运行。仅影响启用 `run_ownership.heartbeat_enabled` 的部署。([#6263])

- **渠道：** 通过 `/connect` 绑定的 Buzz 作者在已参与的话题中回复时，无需再次提及
  机器人。开启 `channel_connections.enabled` 后，管理器只在连接仓库中记录已绑定作者
  的话题映射，而 Buzz 的话题跟随判断只读取 JSON 渠道存储，导致机器人正在回复的话题
  中所有未提及的回复都被静默丢弃。现在 Buzz 会在提及判断之前解析连接，并通过与管理器
  相同的辅助函数（`lookup_thread_id`）查找话题，因此已绑定作者的已参与话题就是管理器
  将复用的话题，旧的 JSON 映射也不再对该作者生效。管理器的斜杠技能白名单检查中有同一读取逻辑
  的副本，也一并修复：尚无话题的已绑定用户此前会按同一会话旧 JSON 话题的智能体进行检查，
  可能被告知已启用的技能不可用。([#6232])

- **记忆：** 读取 DeerMem 智能体记忆时，不再因另一写入同时删除事实而失败。
  `load()`、`reload()` 与全量 `rebuild_index()` 扫描在不持有存储锁的情况下列
  出事实文件，若删除恰好在列出之后、打开文件之前提交，就会对完好的数据抛出
  `MemoryStorageCorruption`：记忆 API 返回 HTTP 500（"Stored memory data is
  corrupted"），提示词注入在该轮丢弃整个记忆块（在 `failure_policy.read:
  fail_closed` 下则使运行失败），全量索引重建则把该事实计为失败。列出后消失的事实现在被视为已删除；仍然存在但无法读取的条目（例如悬空符
  号链接）仍会报告为损坏。([#6255])

- **记忆：** DeerMem 记忆重新加载不再把旧文档固定在缓存中。`reload()`
  此前先读取文档、后计算缓存签名，若两者之间有写入提交（例如后台记忆更
  新器），旧文档就会以新签名写入缓存，之后每次 `load()` 都返回过时的记
  忆，直到下一次写入。`reload()` 现在与 `load()` 一样先计算签名，竞争写
  入只会触发重新读取。([#6238])

- **渠道：** Discord 的渠道连接数据库操作现在在 Gateway 事件循环上执行。
  discord.py 在客户端线程的私有事件循环上投递消息，而 Discord 适配器此前就在该
  循环上 await 连接仓库，但仓库的 SQLAlchemy 引擎与连接池属于 Gateway 循环。在
  PostgreSQL 上开启 `channel_connections.enabled` 时，Gateway 使用过连接池之后的
  第一条 Discord 消息会以 `got Future … attached to a different loop` 失败并被
  丢弃；在 SQLite 上，耗尽连接池的突发流量会以
  `Queue … is bound to a different event loop` 失败，且等待队列会一直绑定在
  Discord 循环上，导致 Gateway 自身的查询随后也以同样方式失败。现在身份查询与入站
  提交一起执行，`/connect` 绑定单独执行，二者都与 Telegram、飞书、钉钉一样经由
  `_submit_threadsafe_coroutine` 在 Gateway 循环上运行；绑定回复经 Discord 循环
  发回，`stop()` 也会在关闭客户端前排空这些任务。输入中提示仍在交接前注册，查询失败时会跳过确认表情，
  并在同一目标没有其他消息依赖时停止该提示，被丢弃的消息不会让机器人显示为仍在处理。([#6214])

- **社区工具：** 共享 SSRF 校验现在拒绝所有非全局地址，包括原先的标志位检查放行的
  `100.64.0.0/10` 共享地址段。该地址段包含 CGNAT 与 Tailscale 主机以及阿里云
  `100.100.100.200` 实例元数据端点，因此 `web_fetch`（crawl4ai、Browserless、
  fastcrw）、`web_capture`、智能浏览器和个人 MCP 连接此前都能访问它们，包括 DNS
  应答可以携带的 IPv4 映射形式 `::ffff:100.100.100.200`。原有的标志位检查仍然保留，
  因为部分非公网形式（例如元数据地址的 NAT64 写法）依然被判定为全局地址。有意通过这些
  工具访问 tailnet 或 CGNAT 主机的运维人员现在需要设置 `allow_private_addresses: true`。([#6202])

- **浏览器：** 智能浏览器不会再因为 SSRF 检查之后发生变化的 DNS 应答而被引向
  内网或云元数据主机。导航检查和逐请求守卫会解析主机名进行筛查，但 Chromium
  建立连接时会再次解析，因此重绑定 DNS 服务器可以对检查返回公网地址、对连接返回
  内网地址。现在每个启动的浏览器的所有 TCP 连接都经过一个按会话创建的本地回环 SOCKS5 代理：
  Chromium 把主机名交给代理，代理按相同的 `allow_private_addresses` 策略只解析一次，
  并且只连接筛查通过的地址。回环流量同样经过代理。WebRTC UDP 不经过代理，不在覆盖范围内。
  通过 CDP 连接的 Chrome 不受影响；
  委托抓取服务（crawl4ai、Browserless、fastcrw）仍在其自身一侧解析，Gateway 无法固定。([#6201])

- **渠道：** Discord 现在会在智能体生成回复期间真正显示"正在输入"提示。`_start_typing()` 调用的
  `channel.trigger_typing()` 已在 discord.py 2.0 中移除（项目要求 `>=2.7.0`），而其循环吞掉了
  所有异常，因此每次都抛出 `AttributeError`，提示从未发送。现在改为 await 2.x 的
  `channel.typing()` 发送一次提示。每个输入提示循环的首次失败以 WARNING 级别记录（缺少权限或持续限流
  在默认日志级别下即可见），之后的失败以 DEBUG 级别记录，而不是直接丢弃。([#6138])

- **社区工具：** SSRF URL 校验在解析主机名时不再阻塞 Gateway 事件循环。
  `validate_public_http_url` 通过阻塞的 `socket.getaddrinfo` 解析主机名，而
  crawl4ai 与 Browserless 的 `web_fetch`、`web_capture`、`browser_navigate`、
  Gateway 浏览器导航路由以及 Live 流的导航输入和 seed 都在异步代码中直接调用它，
  因此模型或用户选择的 URL 一旦遇到缓慢的 DNS 响应，整个查询期间其他请求和流都会停滞。
  逐个检查重定向和子资源的 Playwright 请求守卫也在共享的浏览器事件循环上同步解析，
  会让所有浏览器会话的 Live 画面与输入一同停滞。这些调用方现在通过 `asyncio.to_thread` 运行校验，放行与拒绝的结果不变。
  严格的阻塞 IO 检测新增 `socket.getaddrinfo` 规则，因为 Blockbuster
  默认只包装 socket 方法，不包装模块级解析函数。([#6140])

- **智能体：** 循环检测的整数阈值现在会拒绝 YAML 布尔值，而不是把
  `true` 静默转换为 `1`。此前若配置 `warn_threshold: true` 和
  `hard_limit: true`，第一组工具调用就会达到硬上限并强制终止智能体；
  跟踪窗口、工具频率和按工具覆盖项中的布尔值也会把对应限制缩小为
  1。现在所有整数阈值字段都会在配置加载阶段按字段名报错，同时保持
  有效整数和数字字符串的既有行为。([#6017])

- **智能体：** 应用配置的整数设置现在会拒绝 YAML 布尔值，而不是把 `true`
  静默转换为 `1`。此前若配置 `recursion_limit: true`，所有未自带递归上限的
  Gateway 运行都会在第一个 LangGraph 超级步就触达递归上限；`llm_call` 下的
  整数字段（`retry_max_attempts`、`max_concurrent_calls` 与两个退避延迟）中的
  布尔值也会把重试次数和并发上限缩小为 1。现在全部七个整数字段都会在配置
  加载阶段按字段名报错，同时保持有效整数和数字字符串的既有行为。([#6171])

- **上传：** 文档转换时现在会记录原文件与 Markdown 的归属关系。
  `list_uploaded_files` 只隐藏归属已验证的转换文件，文档大纲也只读取
  记录中指定的 Markdown；用户自行上传的同名文件会正常显示，不会被
  误用作其他文档的大纲。旧版本生成的转换文件没有归属记录，无法与
  用户自行上传的 Markdown 安全地区分。升级后，它们会作为独立文件
  出现在历史列表中，原文档也不再从同名文件推断大纲或预览。启用
  自动转换后重新上传原文件，可以生成有归属记录的新转换文件。([#6101])

- **智能体：** 计划模式下被重试的模型调用不再丢失 `TodoMiddleware`
  已为其排队的待办完成提醒。该中间件在 `wrap_model_call` 中取出提醒；由于
  `LLMErrorHandlingMiddleware` 包裹着它并通过再次调用自己的 handler 来重试，
  第二次尝试在没有提醒的情况下发出，而该 run 已经为它消耗了两次提醒额度中的一次。
  现在 `TodoMiddleware` 会在 handler 抛出时把取出的提醒放回队列，且不重复计数，
  从而让重试带上提醒，上限仍允许发送第二次提醒。成功调用的行为不变；
  若该 run 的提醒状态在此期间已被清除，提醒不会被恢复。([#6132])

- **渠道：** 停止或重启 Slack、飞书、钉钉、Discord 渠道不再冻结 Gateway 事件循环。
  `SlackChannel.stop()` 直接调用 `SocketModeClient.close()`，它会 join SDK 的消息处理线程
  （每次约 0.7 秒），并等待正在执行的事件监听器，而监听器中阻塞的 Slack Web API 调用
  最长可持续到客户端超时；飞书与钉钉则直接以 5 秒超时 join SDK 线程，由于这些线程
  只在致命错误时退出，这次 join 通常会等满 5 秒；Discord 直接以 10 秒超时 join 客户端线程，
  客户端关闭超时或清理缓慢时会用满这段时间。期间 Gateway 上的所有运行、流和渠道
  都会停顿，`POST /api/channels/{name}/restart` 也不例外。现在这些清理都在工作线程中执行；
  Slack 的 close 会被 shield 并跟踪，因此被取消的关闭流程不会中断它，重试的 `stop()`
  会等待同一个 close，而不会再关闭一次。([#6134])

- **中间件：** `_externalize_to_sandbox` 现在校验外部化工具输出的完整字节大小，
  而不再仅使用 `test -s` 检查文件是否非空。此前当远程沙箱写入中途被截断时（如磁盘满
  或管道故障），残缺的文件也会通过校验并把错误路径交付给模型；现在会严格核对字节数与负载一致，
  发生截断时返回 `None` 并回退到内联截断。([#6112])

- **Gateway：** 含非 ASCII 字符的 CSRF token、GitHub webhook 签名、内部认证 token、
  OIDC `state` 或 provisioner `X-API-Key` 现在按常规返回 403/401，而不是 500。
  `hmac.compare_digest` 遇到含非 ASCII 字符的 `str` 参数会抛出 `TypeError`，而
  Starlette 以 latin-1 解码请求头字节，一个 `0xE9` 字节就能让比较崩溃。Gateway 现在通过统一的
  `app.gateway.utils.constant_time_equals` 比较 UTF-8 字节，独立部署的 provisioner
  则在原处编码后比较。此前不存在绕过，请求本就会失败，只是状态码错误。([#6076])

- **智能体：** 上下文压缩的 fraction 触发器与 fraction 保留量现在使用当前运行
  模型的上下文 profile；单独配置的 `summarization.model_name` 只负责生成摘要。
  这避免运行模型与摘要模型的窗口不一致时压缩过晚或过早。中间件发布身份现在
  分别记录 `profile_model` 与 `summary_model`，任一归属变化都会有意刷新该身份。
  ([#5566])

- **事件：** 在 JSONL 后端上，按 run 读取时，若 run ID 无法用作文件名，不再返回
  500。`GET /api/threads/{thread_id}/runs/{run_id}/events`、`.../messages` 与
  `.../workspace-changes` 会把 URL 中的 run ID 原样传给事件存储；在
  `run_events.backend: jsonl` 下，`run.1` 这类 ID 会抛出 `ValueError`，而内存与
  数据库存储返回空结果。现在 JSONL 的读取与删除把这类 ID 视为不存在的 run，写入
  仍会拒绝它。([#6070])

- **智能体：** 运行上下文中带有 `"max_total_subagents": null` 时，现在会使用配置的
  `subagents.max_total_per_run`，而不是抛出 `TypeError`。该键存在时
  `dict.get(key, default)` 会返回 `None`，构建 `SubagentLimitMiddleware` 时该次运行
  便以内部错误失败（Web UI 从不发送该键，但 API 与嵌入式客户端调用方可能发送）。
  Gateway lead agent、`DeerFlowClient` 与系统提示词现在通过同一个辅助函数解析上限：
  `null` 视为未设置，并限制在 1-50，因此面向扩展的 host policy 与 release policy
  报告的也是实际执行的上限，而非超出范围的请求值。([#6088])

- **调度器：** 固定小时的 cron 任务在夏令时回退（DST fall-back）当天不再重复运行两次。
  `croniter` 会返回模糊本地时间的两个实例（首个为 `fold=0`，第二个为 `fold=1`）。
  对于分和时字段不包含通配符的固定任务，现在会跳过第二个重复实例（`fold=1`），保持每天只运行一次
  的契约（Vixie cron 规范），同时通配符计划（如 `0 * * * *`）仍会在重复的小时内每小时正常触发。（Issue #6052, [#6066]）

- **持久化：** SQLite `checkpointer.connection_string` 若写成 `file:` URI，现在会在
  启动时报错，而不是悄悄写到别处。LangGraph 的 SQLite checkpointer 与 Store 打开
  连接串时未传 `uri=True`，SQLite 会把 URI 当作字面文件名：
  `file:checkpoints.db?mode=rwc` 会在工作目录创建同名文件，
  `file::memory:?cache=shared` 会持久化到磁盘，`file:///...` 则无法打开。就绪探针
  却会解析 URI，因此检查的文件与运行时实际使用的不同，并把内存 URI 报告为
  `not_configured`。现在四个 SQLite checkpointer/Store 工厂都会拒绝 `file:` URI，
  错误信息会指明该配置项，`/health/ready` 也会将其报告为不可达。请改用文件系统
  路径或 `:memory:`。([#6069])

- **配置：** `make config-upgrade`（`make dev` / `make start` 也会执行）现在升级的是
  Gateway 实际加载的 `config.yaml`。当 `<checkout>/config.yaml` 与
  `backend/config.yaml` 同时存在时，脚本升级的是 `backend/` 下的副本，而 Gateway
  读取的是 checkout 根目录的副本，因此实际使用的文件仍停留在旧版本，升级却显示
  成功。脚本还会忽略 `DEER_FLOW_PROJECT_ROOT` 以及 `.env` 中设置的
  `DEER_FLOW_CONFIG_PATH`，并在 `DEER_FLOW_CONFIG_PATH` 指向不存在的文件时退回到
  其他文件。现在脚本通过 harness 的解析器
  （`AppConfig.resolve_config_path`）确定文件；`DEER_FLOW_CONFIG_PATH` 不存在或
  `DEER_FLOW_PROJECT_ROOT` 无效时，会以 Gateway 相同的错误失败，而不是升级
  回退文件。([#5991])

- **沙箱：** 在中间件（`ToolOutputBudgetMiddleware` 与 `ReadBeforeWriteMiddleware`）
  中解包 `Overwrite` 包装的沙箱状态。在 delta checkpoint 模式下，分叉或回滚
  的对话交付的 `sandbox` 通道状态会被 LangGraph 的 `Overwrite` 包装。此前直接判断
  `isinstance(sandbox_state, dict)` 会返回 `False`，导致大工具输出无法外部化到沙箱而退化为内联
  硬截断，以及写前读锁作用域丢失有效沙箱 ID。([#6015])

- **doctor：** `make doctor` 现在检查 Gateway 实际加载的配置文件。此前它
  固定检查 `<checkout>/config.yaml`，忽略 `DEER_FLOW_CONFIG_PATH` 与
  `DEER_FLOW_PROJECT_ROOT`：指向不存在路径、会让 Gateway 无法启动的覆盖值仍会
  显示 `✓ config.yaml found` 与 `✓ config.yaml loadable`，而指向其他有效文件的
  覆盖值则会让它检查错误的文件。现在 doctor 通过 harness 自身的解析器确定路径，
  并像 `make dev` 一样处理这两个位置变量：`.env` 中的值覆盖 shell 中的值（未加
  引号的开头 `~` 会展开），`DEER_FLOW_PROJECT_ROOT` 未设置或为空时取仓库根目录。
  Gateway 会拒绝的覆盖值会让 `config.yaml found` 失败并给出 Gateway 的错误，
  其余配置检查随之跳过。([#5987])

- **前端：** 文件上传完成后，乐观显示的用户消息气泡不再丢失引用与对话
  引用标签。上传完成时的更新会用仅含已上传文件的对象替换气泡的
  `additional_kwargs`，因此在服务端回传该消息之前这些标签会消失；随本次
  发送一起暂存的项目附件在上传中和上传后也都不会显示在气泡中。实际提交的
  消息始终完整。乐观副本（上传前后）与提交现在通过同一个辅助函数
  `buildHumanMessageAdditionalKwargs` 构建 `additional_kwargs`。([#5982])

- **调度器：** 修改间隔任务的标题或 prompt 不再返回 500。编辑对话框总是把 `schedule_spec` 与被修改的
  字段一起发送；当节奏没有变化时，`PATCH /api/scheduled-tasks/{id}` 会沿用任务原有的 `next_run_at`——
  而这个值是仓储以 ISO 字符串序列化后返回的。`ScheduledTaskRepository.update()` 原样把它赋给
  `DateTime` 列，于是 SQLite 抛出 `StatementError`（"only accepts Python datetime"），Postgres 抛出
  `DataError`；只有改变节奏才能成功，因为那条路径会重新计算出 datetime。现在仓储在 `update()` 中
  会像 `update_after_launch()` 一样，把接收到的所有序列化时间戳转换回来。([#5964])

- **网关：** `GET /api/skills`、`GET /api/skills/custom` 与 `GET /api/skills/{name}` 不再在事件循环上
  遍历技能目录。三者此前都内联调用 `load_skills()`：它会解析调用者的存储、扫描所有公共与自定义
  技能目录并解析每个 `SKILL.md`，工作量随已安装技能数增长。#5747 已经为自定义技能内容路由把同一
  调用移出事件循环并注明原因，但这三条路由被遗漏了，因此严格的 Blockbuster 门禁会在它们上抛出
  `BlockingError`；在生产环境中，技能树很大或磁盘很慢时，扫描期间该 worker 上的其他所有请求都会
  停顿。现在三者通过一个共享辅助函数用 `asyncio.to_thread` 卸载加载过程。([#5945])

- **网关：** `GET` 与 `PUT /api/user-profile` 不再在事件循环上执行文件系统操作。这两个处理器
  此前在循环上直接解析按用户隔离的 `USER.md` 路径（每次调用都会构造绝对路径）、stat、读取、
  创建用户目录并写入文件，而自定义智能体路由里的其他所有处理器都通过 `asyncio.to_thread`
  卸载这类工作。在严格的 Blockbuster 门禁下这一对处理器会抛出 `BlockingError`；在生产环境中，
  磁盘变慢时会让该 worker 上的其他所有请求随之停顿。现在两者都把整段
  解析-stat-读取 / 解析-mkdir-写入 的流程卸载到线程。([#5935])

- **Docker：** 通过统一入口上传超过 1 MB 的项目文档不再被 nginx 直接以 `413` 拒绝。
  `POST /api/projects/{id}/documents` 是 multipart 上传，Gateway 接受至多
  `uploads.max_file_size`（默认 50 MiB）的文件，但没有任何 nginx location 匹配它，于是请求
  落到 `/api/` 兜底块，被 nginx 默认的 `client_max_body_size 1m` 在到达 Gateway 之前拒绝——
  一个 2 MB 的 PDF 会被拒，而同一个文件上传到会话里却没问题。三份维护中的配置（Docker、
  `make dev`、Helm）现在都为 `/api/projects/{id}/documents` 单独设置 location，沿用会话上传的
  设置（100M 上限、请求体流式转发）以及兜底块原本给予的读超时；兜底块自身保持 nginx 默认值。([#5934])

- **Docker：** 生产栈（`make up` / `scripts/deploy.sh`）现在可以在禁用 IPv6 的主机上启动。
  `docker/nginx/nginx.conf` 同时监听 `[::]:2026`；在以 `ipv6.disable=1` 启动的内核上，这条监听会让
  nginx 在启动时退出，容器因此反复重启，`make up` 永远无法就绪。开发用 compose 文件自 #2027 起
  会在 `/proc/net/if_inet6` 不存在时去掉 IPv6 监听，Helm chart 也做了同样处理；生产用 compose
  文件是唯一还没有这层保护的启动器。现在它使用相同的启动脚本，并以 `exec` 启动 nginx 使其成为
  PID 1。([#5900])

- **部署：** `make up` / `scripts/deploy.sh` 现在会采用写在仓库根目录 `.env` 中的
  `BETTER_AUTH_SECRET` 与 `DEER_FLOW_INTERNAL_AUTH_TOKEN`。此前脚本只检查 shell 环境，随后
  就重新加载已持久化的密钥或生成新密钥并 export；而 Compose 插值时 shell 变量优先于
  `--env-file`，于是部署文档让运维写进 `.env` 的值被悄悄替换：会话用的是运维从未选择的密钥，
  在栈外运行、持有配置 token 的 Gateway worker 则收到 `401`。现在 `.env` 提供的密钥交由
  Compose 自行读取（优先级 shell → `.env` → 持久化文件 → 新生成）。`.env` 是否提供了值由
  Compose 自己决定：脚本用 `docker compose config` 渲染一个只含 `${KEY}` 的桩项目并读回结果，
  因此 `KEY: VALUE` 写法和值内的 `${VAR}` 插值在所有 Compose v2 客户端上都按 Compose 的规则
  计算；解析结果为空的值（例如已 export 但为空的 shell 变量）仍会触发生成，因为 Compose 否则
  会把空值直接传下去。([#5928])

- **技能：** `skill_manage(action="remove_file")` 与 `write_file` 现在可以处理二进制支持文件，
  并会干净地拒绝目录。`.skill` 压缩包可以包含 `assets/logo.png`（安装器只拒绝*可执行*二进制），
  但这两个操作在改动文件之前会先把原有内容按 UTF-8 文本读出（仅用于历史记录），于是二进制
  成员会抛出 `UnicodeDecodeError`，文件既不会被删除也不会被覆盖。像 `assets` 这样的裸支持目录
  也能通过路径校验并抛出 `IsADirectoryError`。现在非文本内容会记录为“无原有文本”，目录路径
  则作为校验错误返回，而不是崩溃。([#5893])

- **模型：** 在旧路径（没有 `reasoning:` 块）上，`when_thinking_enabled` 与 `when_thinking_disabled`
  不再整体替换模型档案的 `extra_body`。两个模板此前都用浅层 `dict.update` 套用，因此档案里与
  `when_thinking_enabled.extra_body.thinking` / `when_thinking_disabled` 模板并列的
  `extra_body: {tool_stream: true}`（`config.example.yaml` 里大多数基于 `extra_body` 的示例都是
  这种写法）在开与关两个方向都会丢失 `tool_stream`，而合成的禁用载荷和契约路径早已是深度合并。
  现在两个旧路径模板同样深度合并。合并语义为：永不删除键，模板只能新增或覆盖，嵌套映射会继承
  档案里的其他键，冲突时以模板值为准。合并还会让模板的 vLLM 开关在两种拼写之间保持权威：当档案
  与模板对开关的拼写不同（`chat_template_kwargs.enable_thinking: false` 并列旧别名
  `thinking: true`）时，模板的值会镜像到档案的拼写上，因此 `VllmChatModel` 与普通的 OpenAI 兼容
  类都会在服务端实际读取的那个键上发送模板的意图——旧路径与契约路径、开与关两个方向均如此。
  非映射类型的模板值按原样转发。迁移提示：由于键永不删除，`when_thinking_disabled` 模板不再能
  清除档案基础 `extra_body` 里设置的键——基础 `extra_body.thinking: {type: enabled, budget_tokens: 4096}`
  在关闭思考时会以 `{type: disabled, budget_tokens: 4096}` 发到 provider，Anthropic 风格的 API 会拒绝。
  `budget_tokens` 之类仅在开启时有意义的键应放在 `when_thinking_enabled` 里，而不是基础 `extra_body`；
  合成的禁用载荷与契约路径此前已是这一行为。模板在合并时会被深拷贝，因此构造参数不会与缓存的
  档案共享对象。([#5894])

- **项目：** 会话文件视图不再为尚无标题的成员会话显示空标题。会话的 `display_name` 在标题
  生成运行之前（或从未运行时）在接口上为 `null`，但文件分组类型将其声明为必填字符串并原样
  渲染，因此在首次回复之前上传的文件会挂在一行空白之下。这类分组现在显示为“未命名”，与
  项目的会话列表一致。([#5879])

- **技能：** 删除包目录为运维方管理的符号链接的自定义技能现在可以成功。存储契约允许
  `custom/` 下的一级链接，但 `delete_custom_skill` 用 `shutil.rmtree` 删除包目录，而它拒绝
  符号链接：删除在写入历史记录之后以 `OSError` 失败，退出时清空了用户的技能投影视图，
  `DELETE /api/skills/custom/{name}` 返回 500。现在只移除链接本身，绝不触碰其指向的外部目录。([#5881])

- **前端：** 子任务渲染状态不再在 `MessageList` 渲染过程中被就地修
  改。子任务同步从渲染阶段移入 effect，因此即使任务上下文尚未发布
  更新，卡片也能立即拿到纯派生自消息的快照——修复了最终流式参数与
  `task_started` 同时到达、但卡片仍保留部分标题或空 prompt 的回
  归。消息参数提供标题、prompt 与子智能体类型；实时状态保留生命周
  期、模型、用量与步骤历史，终态快照仍以 status/result 为准。
  ([#3157])

- **技能：** 技能启用/禁用请求失败时会在设置页明确呈现，而不是被当
  作成功。前端 skills 辅助函数解析响应 JSON 时没有检查
  `response.ok`，因此 skills 列表或切换端点返回的 4xx/5xx 会被当作
  成功处理，即便后端已拒绝变更，UI 仍会翻转开关。非 OK 响应现在会
  留在错误路径上并展示后端错误信息。([#3823])

- **智能体：** 无人值守运行的提示词现在与工具策略保持一致。非交互
  运行会从工具集中移除 `ask_clarification`，系统提示词却仍要求模型
  在遇到歧义时调用它，导致 GitHub、webhook 与定时运行既无法提问也
  无法继续。现在由共享的 `RunInteractionPolicy` 同时驱动工具集与提
  示词——`webhook` 从 issue 与事件上下文推断，上下文不足时以结构
  化的阻塞信息退出；`scheduled`/`autonomous` 做最小且可逆的假设，
  并将高风险歧义报告为阻塞。([#4919])

- **MCP：** 持久化 MCP 任务认领的生命周期现在是取消安全的。在获取
  认领之后调用方被取消，可能让相关行一直被租约占用直到过期、使已启
  动的释放被中途抛弃，或让清理失败覆盖原始的 `CancelledError`；例
  行停机也会被记成任务失败。现在补偿逻辑覆盖认领之后的每一次
  await，语义不明确的操作在前台截止时间之后仍由服务方负责完成，每
  个认领的 lease token 会原子性地拒绝过期代际的写入（堵住一个
  SQLite 竞态）。迁移 `0026` 新增可空的 lease-token 列；MCP 公开
  API 无变化。([#4966])

- **前端：** 流式输出的答案文本不再进入 Thinking 面板。一条同时携
  带推理与答案文本的流式 AI 消息，此前会被归入处理过程的折叠面板直
  到本回合结束，长时间运行时答案可能一直滞留在 Thinking 面板里；这
  类消息现在会立即渲染为助手气泡，而普通的工具前解说仍保持折叠归
  组。bash 工具对模型可见的契约也写明了跨平台本地环境探测方式——
  先执行 `uname -s`，在 Darwin 上使用 `sw_vers`，遇到被阻断的绝对
  路径时用仅命令式探测恢复。([#5001])

- **运行时：** 加固 provider 边界处的模型响应恢复。空的已完成响应
  可能让 run 在没有可用答案的情况下结束，被长度上限截断的响应则可
  能把截断的工具调用带入循环。真正的空停止现在会在模型边界重试一次
  （每次 run 共享一次重试）；重试耗尽时以同一步骤内可见的 fallback
  收场，而不是隐藏的图级恢复回合；检测到长度上限时会丢弃该响应中的
  所有工具调用，即使参数已解析成功。DeepSeek 思考模式的历史会在
  assistant 工具回合上保留 `reasoning_content`。([#5080])

- **沙箱：** 沙箱所有权租约 TTL 溢出现在会在配置校验时被拒绝。
  `renewal_interval_seconds` 与 `ttl_multiplier` 各自都校验了有限
  性，但二者的乘积可能溢出为 `inf`，直到第一次写入租约才失败，或悄
  悄改变承诺的时序。非有限的派生 TTL 与亚毫秒的 Redis TTL 现在都会
  被拒绝，Redis TTL 上限为有符号 64 位毫秒范围的一半，且小数毫秒向
  上取整，使存储的租约绝不会短于校验值。([#5104])

- **子智能体：** 在释放运行时资源之前先关闭子智能体图流。协作式取
  消可能在未显式关闭活跃的 `agent.astream()` 迭代器的情况下返回终
  态结果，导致执行器在图流拆除仍在进行时就释放沙箱租约并发送任务停
  止通知。现在图流会被保留并在终态化与释放之前关闭；若关闭也失败，
  则以原始的流错误或宿主取消为准；拆除超过 10 秒仍未完成会记录告
  警。([#5221])

- **composer：** 将 `context` 保留为斜杠命令别名。
  `/context compact` 是 composer 的内置命令，但 `context` 此前未在
  共享 slash-skill 契约中保留，因此某个技能可能抢占该别名并将其遮
  蔽。共享契约现在保留 `context`，前端与后端的斜杠解析经由它保持一
  致，IM 渠道的命令分类不受影响。([#5279])

- **调度器：** 一次性任务的执行时刻在编辑标题与 prompt 后保持不
  变。调度控件在挂载时会把存储的时间戳转换为分钟精度的本地时间再转
  回去，因此在纽约 `2026-11-01T06:30:00Z` 会被保存成 `05:30:00Z`，
  普通时间戳则会丢失秒与毫秒——一次仅改元数据的编辑就悄悄移动了运
  行时刻。编辑表单现在会快照原始时间戳、本地输入值与时区，并在时间
  或时区变更之前始终重新发出原始的 `run_at`。([#5330])

- **调度器：** 一次性调度表单现在会拒绝被夏令时跳过的墙上时间。纽
  约的 `2027-03-14T02:30` 在转成 UTC 再转回来后变成 `01:30`，因此
  创建与编辑可能保存下与预览不同的时刻。表单现在会校验“本
  地→UTC→本地”的往返一致性，不一致时给出本地化的内联提示并把输
  入标记为非法，在校正之前发出空的 schedule spec，并保持 Create
  （以及编辑保存）禁用。([#5348])

- **沙箱：** 在异步重绑期间排空（drain）上一个沙箱的释放。异步重绑
  路径此前通过裸的
  `await asyncio.to_thread(provider.release, ...)` 释放上一个沙箱
  客户端；取消调用方只会取消等待者，让每线程的生命周期串行器在旧释
  放仍在运行时就继续往下放行，于是后续同一线程的生命周期转换可能与
  旧释放重叠。三条异步的“释放上一个”路径现在改经具备取消安全性的
  `run_sync_lifecycle_operation()` 辅助函数，它会持有串行器直至旧
  释放完成，然后再传播原始的 `CancelledError`。([#5498])

- **子智能体：** 关闭被停止的 run 留在委派台账中处于进行中的条目。
  点击 Stop 时，`task` 工具会取消子智能体并重新抛出取消异常，因此
  不会写入 `ToolMessage`，台账中的委派也就一直停留在
  `in_progress`——此后每次模型调用都会被告知该工作“已委派；请勿
  再次委派”，并去等待一个永远不会到来的结果。当 run 以一条新的用
  户消息启动时，`DurableContextMiddleware` 现在会把这类条目标记为
  `cancelled`（“已取消的尝试；可在调整计划后重试”）。恢复的
  run、共享同一 run id 的目标延续以及已有结果的条目均不受影响。
  ([#5507])

- **前端：** 让澄清（clarification）文本不再落入执行步骤面板。伴随
  `ask_clarification` 调用的回答文本此前渲染在带边框的执行面板内
  部，提交一条隐藏回复后，先前已完成的回答气泡又会在续流期间被挪回
  面板内。澄清结果现在充当已完成 run 的边界，因此更早的回答在续流
  与重连期间都能留在会话中；伴随文本则与原始消息一起在面板外渲染一
  次，消息与工具结果的关联以及用量统计均保持不变。([#5508])

- **projects：** 在 Gateway 关机被取消时排空（drain）回收站对账的
  文件工作线程。取消启动期的回收站保留清扫只会取消 asyncio 等待
  者，其 executor 工作线程仍会继续遍历/stat/unlink 文件，因此
  `_shutdown_startup_trash_sweep()` 可能在游离的工作线程仍在改动
  projects 目录树时就完成 Gateway 的拆除。两个对账用的
  `run_file_io()` 操作现在都经由具备取消安全性的 `await_drained()`
  辅助函数排空：已启动的工作线程先到达终态，然后取消才传播，后续阶
  段不再启动。钩子超时仍是宽限完成的预算，而非取消后的硬上限。
  ([#5511])

- **MCP：** 裸文件名重写改为按字面插入，而不是当作正则替换模板。
  `_rewrite_unique_bare_filenames` 此前把关联得到的
  `/mnt/user-data/...` 路径作为模板传给 `Pattern.subn`，因此文件名
  中的字面反斜杠（在 POSIX 上向 stdio MCP 服务器传一个 Windows 风
  格路径，会创建一个字面命名为 `screenshots\q3.png` 的文件）要么使
  工具调用转换抛出 `re.error: bad escape`，在服务器已经写完文件之
  后让整个调用失败；要么——对 `re` 接受的转义——把转义字节（`\r`
  变成 CR）静默替换进返回的路径，随其进入对话记录与 checkpoint。替
  换现在改经可调用对象，路径按原样插入。([#5522])

- **nginx：** 允许绑定模型的 `/api/` 与 `/api/skills` 请求存活超过
  60 秒。兜底的 `location /api/`（例如 `POST /api/runs/wait`——
  nginx 掐断上游连接时还会连带取消该 run——以及
  `POST /api/input-polish`）与 `location /api/skills`（`.skill` 安
  装要用串行 LLM 调用扫描每个归档文件）此前仍沿用 nginx 60 秒的
  `proxy_read_timeout` 默认值并以 `504` 失败。这两个 location 现在
  都设置 `proxy_read_timeout 600s`，与绑定模型的 location 一致；适
  用于 Docker、`make dev` 与 Helm 的 nginx 配置。更具体的 location
  不受影响。([#5524])

- **子智能体：** 在调用方被取消时排空（drain）其自有的
  batch-service 停止过程。`SubagentRuntime.stop()` 此前在等待
  `SubagentBatchService.stop()` 之前就清掉了自己的 batch-submitter
  标志；一次被打断的等待会让 runtime 报告没有 submitter——后续的
  `stop()` 调用立即返回——而其自有的服务仍在停止途中，因此
  runtime 自有的批量工作可能比 runtime 的生命周期所有权活得更久。
  停止现在在一个强持有的任务中运行，该任务被 shield 并在反复取消下
  排空；调用方第一个 `CancelledError` 只在自有停止到达终态之后才传
  播。([#5525])

- **记忆：** 在 lifespan 被取消时排空（drain）Gateway 的记忆关机工
  作线程。flush 与后端关闭此前是两个独立的 `asyncio.to_thread()`
  等待，因此取消 lifespan 任务只会取消等待者：`manager.close()` 可
  能在 flush 工作线程仍在运行时启动——在一条进行中的 flush 之下关
  闭后端连接——而反复取消则可能让关闭工作线程彻底脱离。Manager 解
  析、`shutdown_flush()` 与 `close()` 现在组合为单一的自有关机操
  作，经具备取消安全性的 `await_drained()` 辅助函数排空；调用方第
  一次取消只在已启动的工作到达终态之后才传播。([#5531])

- **沙箱：** 把恰好填满的沙箱搜索结果报告为完整。AIO、E2B、
  OpenSandbox、Tenki 与 BoxLite provider 中的 `glob` 与 `grep` 此
  前把“收集到 `max_results` 个匹配”当作 `truncated=True`，于是一
  棵恰好含有这个数量合格匹配的树会让智能体误以为搜索不完整，从而徒
  劳地重跑或收窄搜索。过滤后匹配的截断判断现在会多看一个匹配再下结
  论——真正被丢弃的匹配仍报告为截断——匹配本身与远端原始输出的上
  限均不变。([#5534])

- **threads：** 线程删除时安全清理持久化记录。
  `DELETE /api/threads/{id}` 此前会移除线程目录、checkpoint、浏览
  器会话与 meta 行，却把 `run_events`、历史的 `runs` 行和
  `feedback` 留在原地——删除之后消息流仍可读（owner 检查在 meta
  行缺失时通过），重建同一线程 id 会继承被删线程的消息。删除现在还
  会移除 runs、run events 与 feedback，按 owner 限定并在既有的删除
  预留内尽力而为；run 清理只删除 `operation_kind == "run"` 的行，
  因此进行中的删除预留得以幸存。持久化事件存储采用显式的每线程变更
  围栏（fence），并发获准的写入者再也无法在删除返回后为已删除的线
  程提交行。([#5535])

- **threads：** 重新打开聊天后重新加入进行中的 run。SSE 重连路径此
  前只知道存于当前标签页 `sessionStorage` 中的 run id，因此重新打
  开浏览器或新开标签页会丢失该指针，而服务端的 run 仍在继续。现在
  打开一个没有重连指针的线程时会发现最新的 pending 或 running
  run，在加入之前先持久化指针（使停止/取消仍指向正确的 run），并重
  新加入其可恢复的流；恢复失败会以有界的 1s/2s 延迟重试两次；指针
  一致时会抑制重复加入。([#5536])

- **渠道：** 在启动被取消时回滚已部分启动的渠道服务。
  `start_channel_service()` 此前在等待 `ChannelService.start()` 之
  前就发布了全局单例，因此在部分获取资源后被取消会直接退出而不停止
  服务，留下一个启动从未完成的单例。启动失败/取消现在会回滚部分启
  动的服务，并用 `await_drained()` 在反复取消下排空回滚；单例只在
  清理成功后才清除，清理失败则保留它，供后续关机重试。([#5537])

- **Docker：** 新增 `make prod-logs` 作为生产栈的日志入口，并修复
  `make docker-logs` 在生产环境启动后静默退出的问题。`make up`
  运行的是 compose 项目 `deer-flow`，而 `make docker-logs`
  跟踪的是开发项目 `deer-flow-dev`，此时后者没有任何容器，
  因此命令什么也不打印。`scripts/docker.sh logs --prod`
  现在用同一个 compose 文件、`--env-file ../.env` 以及
  `deploy.sh` 导出的插值默认值来跟踪生产栈（缺少这些默认值时，
  在没有 `.env` 的检出上 compose 无法解析生产环境的 volume
  定义）；开发栈日志在没有任何容器时会打印一条指向
  `make prod-logs` 的提示。([#5538])

- **前端：** 推理内容抽取现在会保留围栏、缩进与行内代码中的字面
  `<think>` 标签，包括流式输出期间尚未写完的代码。
  此前解析器只保护紧跟在反引号之后的起始标签，因此一段讲解
  `<think>` 标签的代码示例会被移入推理折叠区——
  破坏渲染出的回答与复制出的文本——而一个字面的未闭合起始标签会吞掉
  其后的说明文字。
  字面代码之后真正的已闭合或流式推理仍会被正常抽取，
  且真实推理内部的 Markdown 分隔符不再妨碍定位其闭合标签，
  因此推理中未闭合的围栏无法再藏住回答。([#5540])

- **上传：** 构建文档摘要时会处理上传 Markdown 中的 UTF-8 BOM。
  行首 BOM 会让大纲抽取器无法识别第一个标题或首个代码围栏——
  在围栏场景下，代码注释会被当成文档标题、
  闭合围栏会被误认为起始围栏，从而遮住真实章节——而仅由 BOM
  组成的首行还会占用一个兜底预览槽位。大纲与预览现在改用
  `utf-8-sig` 读取，它会消费可选的 BOM，同时保留普通 UTF-8
  内容、内嵌的 U+FEFF 字符、物理行号以及原始上传字节。([#5541])

- **网关：** 准备重新生成（regenerate）线程时，
  会保留已确认的澄清卡片答案。重新生成端点此前只挑选可见的 human
  消息，而澄清卡片答案是以带 `human_input_response` 元数据的隐藏
  `HumanMessage` 对象存储的，因此它可能跳过已确认的答案、
  改为重放更早的可见提示。现在一个专用于重新生成的谓词会接受
  `human_input_response` 结构合法的隐藏消息，
  并保留其隐藏与请求关联元数据；摘要、目标控制消息、
  格式非法的隐藏响应以及无关的内部消息仍会被拒绝。([#5544])

- **沙箱：** 把 `remote_list_dir_command` 与
  `remote_search_command` 探测脚本包进子 shell，使其末尾的 `exit`
  无法杀掉 AIO 沙箱隐式的常驻 shell。裸 `exit` 会终止会话
  shell，服务器对该 `exec_command` 请求的响应因此永远无法完成，
  客户端无限挂起——这使得每一次 `list_dir`/`grep`/`glob`
  调用都成为确定性的卡死点，并让发出并行 `[ls, bash]`
  工具调用的整个 run 陷入死锁。输出标记与退出码仍会从子 shell
  正常传递；发生变化的只有探测脚本。([#5546])

- **上传：** 删除的是请求的上传条目，
  而非符号链接解析出的目标文件。`delete_file_safe`
  此前会先解析请求路径再删除解析结果，因此放置在上传名上的符号链接
  （沙箱将上传目录映射为可写）会让
  `DELETE /api/threads/{id}/uploads/{filename}`
  删掉目标文件及其配套 `.md`、把悬空链接留在原地，
  并为错误的文件返回 `200`。现在会检查并删除请求的条目本身：
  符号链接与其他非普通文件条目一样返回 `404`；
  指向上传目录之外的链接仍返回 `400`；配套 `.md`
  的名字取自请求的文件。普通文件的删除行为不变。([#5547])

- **扩展：** 让扩展服务的关闭在宿主取消之下仍能完整排空（drain）
  到底。Gateway 用 `AsyncExitStack` 注册扩展服务清理，却直接
  await `stop_services()`，因此当扩展的 `stop()`
  阻塞期间落入取消时，清理回调会被中止，栈展开在扩展持有的资源仍然
  存活时继续进行，破坏了该栈本应提供的所有权顺序。
  关闭现在经由可取消安全的 `await_drained()` 辅助函数执行，
  后续运行时拆卸会等扩展服务在每服务超时预算内到达终态。([#5549])

- **记忆：** 按键名报告非法的 `memory.backend_config` 取值，
  而不是抛出不具名的 traceback。Honcho 后端通过仅判断假值的
  `or {}` 回退读取 `failure_policy`、`workspace_overrides` 与
  `user_peer_overrides`，因此最自然的 YAML 写法——
  不加引号的字符串形式 `failure_policy: fail_closed`——
  会以真值非映射的形态留存，随后以
  `AttributeError: 'str' object has no attribute 'get'` 崩溃，
  既不指明键名也不提 `backend_config`。现在，
  非映射取值会作为配置错误被拒绝并指明键名；假值仍表示未设置。
  mem0 与 OpenViking 后端也为数值开关（`top_k`、`timeout_seconds`
  等）加上同样的键名保护，取代会漏出不具名 `TypeError` 的裸
  `int()`/`float()` 转换。([#5555])

- **MCP：** 按线程化身（incarnation）限定 MCP
  会话与持久任务（durable task）的访问范围。删除后重建同一线程 ID
  会复用上一个生命周期的持久 MCP 会话作用域，
  而且由于这些操作只按用户与 thread ID 限定作用域，
  替身线程可以列出、读取并请求取消旧生命周期创建的持久任务。
  服务端持有的线程化身现在会传入智能体运行时：非遗留 MCP
  会话获得带版本的 `(user, thread, incarnation)` 作用域，
  持久任务的列表、详情与取消绑定到调用方捕获的化身与当前化身，
  并且在远端提交与本地持久化之间线程被删除或重建时，
  提交会被原子地拒绝。显式的遗留 `NULL` 化身保留激活前的作用域，
  worker 轮询与取消仍通过创建会话正常工作，
  化身字段也不会出现在公开的任务响应中。([#5556])

- **子智能体：** 远程子智能体验收探测现在能识别空的普通文件。GNU
  `stat -c %F` 会把零字节文件报告为 `regular empty file`，
  而远程大小与可读性探测此前只接受 `regular file`，
  因此空工件会被当作 `NONREGULAR` 拒绝，即使文件存在且可读，
  `exists`、`non-empty` 与 `file_written` 也都停留在
  UNVERIFIED。现在两种标签都被接受：存在且可读的空文件可以满足
  `exists` 与 `file_written`，`non-empty` 则给出确定性的否定结果。
  符号链接、FIFO 与路径包含检查不变。([#5559])

- **前端：** `web_fetch` 工具步骤标题现在取自抓取所得 Markdown
  首个非空行。`extractTitleFromMarkdown()` 此前只接受开头字符正是
  `# ` 的文档，因此第一个标题之前出现的空行或最多三个空格的缩进——
  CommonMark 允许、crawl4ai 后端也会原样透传——
  会让会话记录失去步骤标题并静默回退到原始 URL。
  缩进的代码块仍不计为标题；空标题则不产生标题，而不是留下字面的
  `#`。([#5560])

- **沙箱：** 阻止 E2B 对账（reconciliation）复活预热池中的沙箱。
  每一轮对账都会对停放在预热池中的沙箱发起
  `Sandbox.connect()`——SDK 会把它规范化为一次 300 秒的超时更新，
  把远端过期时间不断向前推——并且第一轮就会把预热沙箱收回活动集合，
  使其永远不再被释放；空闲但计费的 VM
  因此无限期存活并占用容量槽位。对账现在把本地跟踪的沙箱（无论活动
  还是预热）视为权威，绝不用 `connect()` 探测它们，
  通过缓存的客户端刷新活动沙箱的 TTL，并清扫停放超过
  `sandbox.idle_timeout` 的预热条目，释放其所有权租约、
  挂载结果与容量跟踪。预热沙箱现在会真正按配置的
  `sandbox.idle_timeout` 过期。([#5562])

- **utils：** 对无内容的消息返回空文本，而不是字面字符串
  `"None"`。`message_content_to_text(None)`
  此前会把参数字符串化，因此无内容的子智能体最终消息绕过了
  `No response generated` 哨兵，无内容的结构化 LLM
  错误回退会隐藏其 `error_detail`，
  任务连续性归档也未能跳过空文本。只有 `None` 内容被视为空——
  字面字符串 `"None"`、`0`、`False` 与列表块转换均不变。([#5563])

- **doctor：** `make doctor` 现在会校验基于 CLI 的模型凭据内容。
  此前只要凭据路径存在，检查就会把 Codex 与 Claude
  认证报告为健康，因此空文件、已登出、格式非法或已过期的文件，
  都会得到绿色对勾，而模型加载器实际拿不到可用令牌。Codex
  `auth.json` 现在会针对全部三种受支持的令牌布局进行校验，Claude
  `.credentials.json` 则通过 `claudeAiOauth.accessToken`
  校验并计入运行时的一分钟有效期缓冲；文件缺失、是目录、非对象
  JSON、空令牌与无效的有效期取值都会按提供方分别报告失败，
  并附上既有的修复提示。该检查仍只用标准库、离线且经过脱敏；
  环境变量与文件描述符来源仍是不消费的存在性检查。([#5567])

- **中间件：** 让触到长度上限的回合干净收尾，而不是让
  `TodoMiddleware` 重新唤起模型。当模型在发出 `write_file`
  调用的同时达到单次响应的输出上限（`finish_reason=length`），
  被抑制的调用仍会触发 todo 完成提醒跳转（`jump_to=model`），
  把同样超限的调用再次发向同一个上限——最多产生三次徒劳、
  携带垃圾碎片的响应，而非一条干净的截断提示。现在当
  `model_length_termination` 标记存在时 `TodoMiddleware`
  会跳过提醒跳转；即使有部分文本留存也会追加长度提示（顺带修复了
  `append_visible_text` 会静默丢弃字符串内容的潜在缺陷）；并且
  `write_file` 的模型可见描述会标注配置的 `max_tokens`
  输出预算，以免模型把 80 KB 流式天花板当成单次写入上限。([#5569])

- **RAGFlow：** 文档选择现在按每批最多 100 个 ID 分批校验。在
  1000 篇文档的 scope 上限内，单个数据集选超过 100 篇本就合法，
  但此前的校验把全部 ID 放进一个请求发送，提供方会拒绝，导致
  `knowledge_search` 在检索开始前就失败。
  现在选择按提供方可接受的批次大小校验，保持输入顺序，
  并对缺失或不可搜索的文档保留 fail-closed 行为，
  同时在多个数据集之间共享同一个并发预算。([#5572])

- **持久化：** PostgreSQL 引导期 advisory 解锁现在能跨取消完成。
  `_postgres_lock()` 的 `finally` 中该解锁此前是直接 await 的，
  因此当 `pg_advisory_unlock` 仍在执行时到达的启动/lifespan
  取消可能中止释放，并把仍持有引导互斥锁的连接归还连接池。
  现在释放通过取消安全的 `await_drained()` 辅助函数，
  在获取锁的同一连接上完成。([#5573])

- **持久化：** Gateway 关停时引擎处置现在能跨取消完成。
  `close_engine()` 此前直接 await `AsyncEngine.dispose()`，
  因此处置被阻塞期间的取消会让关停提前返回，而进程级全局的 engine
  与 session factory 仍指向一个被部分处置的资源。
  现在处置通过取消安全的 `await_drained()` 辅助函数完成，
  全局引用在完成前保持发布，过期的清理也无法再抹掉替换后的新引擎。
  ([#5576])

- **渠道：** 发给 Telegram
  机器人的照片和文件现在能下载并送达智能体。两个 bug 叠加：
  下载在管理器事件循环上新建连接，以笼统的 `NetworkError` 失败；
  且落盘的文件被写成 `0600 root:root`，非 root 的沙箱用户读取时报
  `Permission denied`。下载现在经由绑定到该事件循环的下载 bot，
  入站文件获得沙箱可读的权限，失败时会记录底层原因并对含 token 的
  Bot API URL 打码。([#5581])

- **模型：** 顶层不是 JSON object 的 Codex
  认证文件现在按“此来源无凭据”处理。`~/.codex/auth.json`（或
  `$CODEX_AUTH_PATH`）中的数组、字符串或数字此前会在
  `CodexChatModel` 构造时抛出 `AttributeError`，抢在文档记载的
  `Codex CLI credential not found` 错误之前；
  加载器现在会记录日志并继续回退。([#5584])

- **记忆：** 显式的 `confidence: 0.0` 不再被当作 0.5
  默认值参与评分。两处读取点用 `or 0.5` 兜底该字段，
  无法区分“显式为零”与“未设置”，因此零置信度的事实被默认权重抬高，
  排名也因写入路径所用的索引不同而不一致。现在无论走 FTS5
  索引还是子串回退，零都严格排在 0.5 之下；缺失或 null 的
  confidence 仍默认为 0.5。([#5586])

- **技能：** 现在能加载带 BOM 保存为 UTF-8 的 `SKILL.md`。
  front-matter 锚点此前会拒绝记事本和 PowerShell 的
  `Set-Content -Encoding UTF8` 写入的前导 `U+FEFF`，导致 Windows
  上编写的技能无声地从目录中消失、没有任何告警。
  该标记现在由共享的编译锚点消费，不会进入技能元数据、
  渲染后的指令或 skill-context 描述，且该模式在加载器、
  校验器与中间件中的三份副本也不会再漂移。([#5588])

- **模型：** 跳过 `expiresAt` 非数字的 Claude Code 凭据来源。
  字符串、null、列表或对象值会让加载器抛出 `TypeError`
  并中断查找循环，因此 `$CLAUDE_CODE_CREDENTIALS_PATH`
  处的一个损坏文件会让所有 `ClaudeChatModel` 永远到不了
  `~/.claude/.credentials.json`；
  现在该来源会像同类守卫一样被跳过并记录 debug 日志。([#5591])

- **技能：** 显式为空的 `allowed-tools` 现在渲染为无工具。
  技能元数据渲染器此前对该字段做真值判断，因此声明
  `allowed-tools: []` 的技能会展示 `Allowed tools: (all)`，
  而工具策略却剥掉所有业务工具——模型在规划时依据的正是这些会被拒绝
  的工具。现在空声明渲染为 `(none)`；
  省略或非空的声明仍按原样渲染。([#5593])

- **网关：** 将 Windows 的 `image/svg` MIME 别名归类为活动内容。
  在 Windows 上，MIME 数据库把 `.svg` 映射为 `image/svg`
  而非标准的 `image/svg+xml`，
  而共享的活动内容分类器只识别标准类型，因此 SVG artifact、
  `.skill` 归档成员和项目文档可能被内联提供而不是强制下载。
  现在所有主机均视该别名为活动内容。([#5594])

- **模型：** 在 Codex 的 `account_id` 进入请求 header 前容忍
  null。`or` 链式兜底让 JSON `null` 以 `None` 形式穿过加载器，
  导致 `CodexChatModel` 构造在 `self._account_id[:8]` 处崩溃；
  数字型 `account_id` 则稍后因 `httpx` 拒绝非字符串的
  `ChatGPT-Account-ID` header 而失败。null 现在回退到未知账户值
  `""`，其他非字符串会被字符串化。([#5601])

- **LLM：** 熔断器探针结算现在按代次与归属加围栏。
  `LLMErrorHandlingMiddleware` 此前无条件结算成功与失败，
  因此一个在较旧闭合代次下准入的请求，
  可能在较新的恢复探针被取走之后才完成，进而在故障期间闭合熔断器、
  重新打开它并丢弃一个健康探针，或释放另一个调用的探针。
  现在每次准入都会捕获熔断器代次，且成功、
  失败或释放只有在代次匹配——半开状态下还要求探针 token
  精确匹配——时才会改动熔断器。([#5602])

- **记忆：** 拒绝永远无法解析的 Honcho `base_url`。该字段此前
  读取时没有任何校验，因此内部主机的自然省略 scheme 写法
  （`base_url: honcho:8000`）在启动时被接受——httpx 把主机名
  解析成了 scheme——随后记忆的每次操作都以不支持的协议错误
  失败，或者在 Gateway 一路绿灯的情况下静默返回空结果；
  api_key 明文 HTTP 防护同样被跳过，因为它只匹配字面的
  `http://` 前缀。现在格式错误的值会在 Gateway 启动时快速失败，
  与文档声明的行为一致；而今天能够解析的每一个 URL 都继续照常
  工作。([#5607])

- **子智能体：** 显式为 0 的批量上限现在按名字上报，
  而不再替换为默认值。`SubagentBatchService.submit()` 此前
  用 `or` 解析 `max_live_items` / `max_running_items`，
  调用方传入的 `0` 会被当作"未提供"并静默换成配置的默认值
  ——一个要求零并发的 `batch_task` 实际上每次同时跑三个——
  而配上较小的 `max_live_items` 时，请求还会因一个它并未
  违反的上限被拒绝。两处解析现在改为与 `None` 比较，显式的 `0`
  会到达范围守卫并按名字被拒绝；键缺省仍然表示
  "使用配置的默认值"。([#5609])

- **沙箱：** 远程 `list_dir` 输出现在会丢弃被忽略的目录。
  本地沙箱会跳过 `node_modules`、`.git` 等忽略模式，
  但同一调用在远程沙箱中会把它们下面的每一条路径都列出来，
  直到 500 行上限——尽管远程的 `grep` 与 `glob` 早已
  把这些路径视为不可见。共享的远程解析器现在会丢弃
  包含被忽略目录名的条目，并像本地遍历那样相对列举根进行匹配：
  显式列举一个被忽略的目录仍然可行，完全被忽略的目录则返回
  空而不是 `FileNotFoundError`。([#5612])

- **中间件：** 上下文压缩时会丢弃过期的 todo 提醒。
  todo 提醒注入之后，压缩可能把旧的 task 状态摘要进去，
  或把过期提醒留在保留的消息尾部，这也会阻止
  `TodoMiddleware` 从当前 `todos` 状态重建任务上下文。
  自动与手动压缩现在都会在选择摘要与保留分区之前
  排除 `todo_reminder` 快照，当前 todo 状态得以保留：
  当不再有可见的 `write_todos` 调用时，中间件会在下一次
  模型调用前重新生成提醒。([#5614])

- **沙箱：** Tenki 的 `read_file` 现在支持
  `start_line`/`end_line`。Tenki provider 此前只接受 `path`，
  因此区间读取——智能体继续被截断读取的常规方式——会抛出
  `TypeError: ... unexpected keyword argument 'start_line'`，
  并被渲染成笼统的读取错误。它现在与同类 provider 一样进行切片，
  负数边界的钳制方式与本地沙箱一致。([#5616])

- **持久化：** PostgreSQL schema 引导连接关闭现在能跨取消排空完成。
  `ensure_postgres_schema_async()` 此前用一个裸 `await` 关闭
  专用的 psycopg 连接，因此 lifespan 拆除期间到来的取消
  可以打断关闭并直接返回，而连接仍然存活。
  关闭现在经过取消安全的 `await_drained()` helper，
  它会把调用方的取消推迟到持有的连接完成关闭之后。([#5617])

- **运行时：** 运行时 provider 的拆除现在能跨取消排空。
  checkpoint-cache 与 stream-bridge 的 provider 上下文管理器
  持有自己的后端，并在上下文退出时直接 await
  `aclose()`/`close()`，因此拆除中途到来的宿主取消
  可以打断关闭并返回，而 memory 或 Redis 后端仍然存活。
  memory 与 Redis 后端的这两处关闭现在都经过取消安全的
  `await_drained()` helper；取消只在持有关闭完成后传播。([#5622])

- **Helm：** 启用共享 home PVC 时，provisioner 的状态根目录
  现在与 Gateway 对齐。chart 此前只设置 Gateway 的
  `DEER_FLOW_HOST_BASE_DIR`，provisioner 仍停留在
  运行时默认的 `/.deer-flow`，因此 Gateway 合法的技能投影
  路径落在 provisioner 允许的 base 之外，在 `USERDATA_PVC_NAME`
  模式下可能在创建沙箱前就被拒绝。
  provisioner 现在收到相同的逻辑根目录，投影因此映射到 PVC 上的
  `deer-flow/<suffix>`；`persistence.home.enabled=false` 时
  该变量仍不设置。([#5625])

- **client：** 内嵌客户端现在会尊重智能体的 MCP 插件选择。以
  `mcp_plugins: [installation-A]` 保存的智能体通过
  `DeerFlowClient` 仍会收到所有已启用 MCP 服务器的工具，
  空的选择同样被忽略，委派任务也不继承智能体的选择。
  客户端现在在加载工具时应用保存的选择，并在每次 run 时
  将其传给委派任务（包括缓存图 run）；
  选择以无序集合的形式加入图缓存键，`reset_agent()` 之后
  保存的配置变更仍然生效。([#5630])

- **持久化：** Alembic 迁移 worker 现在能跨取消排空。
  `bootstrap_schema()` 在 `stamp`/`upgrade` 于
  `asyncio.to_thread()` 中运行期间持有 SQLite 进程内
  互斥锁或 PostgreSQL advisory lock，但这些 await 都容易
  被取消打断：取消宿主任务可能在工作线程仍在变更
  schema 状态时从引导临界区返回，让第二次引导与
  进行中的迁移重叠。现在每个 Alembic worker await 都经过取消安全的
  `await_drained()` helper；worker 完成后取消才传播。([#5631])

- **沙箱：** AIO 沙箱现在会强制执行命令超时。
  `AioSandbox` 此前忽略调用方提供的超时，
  `sandbox.bash_command_timeout` 从未生效——
  长时间运行的命令会一路跑完，卡住的持久 shell 请求
  也会一直占着沙箱级串行化锁，阻塞同一客户端的后续操作。
  受支持的 AIO 镜像上的命令现在携带服务端 `hard_timeout`
  （被冻结的旧 `:latest` 镜像只获得有界的主机端等待），
  结果不明确时绝不重放，`sandbox.bash_command_timeout` 现在成为
  provider 默认值。([#5634])

- **渠道：** Slack Socket Mode 的连接失败现在会被记录，
  而不是被丢弃。`SlackChannel.start()` 通过 `run_in_executor()`
  `SocketModeClient.connect()` 并丢弃返回的 future，
  因此被拒的 `app_token`（或连不上的 Slack）让机器人无声死亡——
  日志显示 `Slack channel started`，异常只在垃圾回收时以 asyncio 的
  "Future exception was never retrieved" 形式浮出水面。
  连接失败现在连同 traceback 一起记录，与 Telegram、Discord
  渠道已有的做法一致。([#5640])

- **MCP：** stdio MCP 服务器配置的 `cwd` 现在会被尊重。
  `McpServerConfig` 以 extra 字段接受了该设置，但
  `build_server_params()` 在任何一条启动路径看到它之前
  就把它丢掉了——因此配置了工作目录的服务器在脚本路径
  为相对路径时可能发现失败，或用绝对路径发现成功、
  随后在池化工具调用中的相对文件读取上失败。
  现在该目录在非空时（包括环境变量引用）会转发给 stdio 连接，
  HTTP/SSE 则省略；省略、`null` 或空值保持默认行为。([#5643])

- **技能：** SkillScan 现在从 AST 读取 Python 密钥赋值。
  `secret-env-assignment` 规则此前用 `name[:=]value` 正则
  扫过所有文本文件，这会误读 Python：带类型的可选参数默认值
  （`token: Optional[str] = None`）和
  `api_key = os.getenv("...")`——该规则自己文档写明的整改
  方式——都被报告为硬编码凭据，使未改动的内置技能也过不了
  评审门禁。Python 源码现在从其 AST 分析，只报告真正的字面量值；
  非 Python 文件的覆盖不变，并有一个测试钉住
  内置技能保持干净。([#5648])

- **持久化：** 数据库自动建库维护引擎的释放现在能跨取消排空。
  `_auto_create_postgres_db()` 此前用一个裸
  `await maint_engine.dispose()` 释放一次性引擎，
  因此首次启动缓慢时到来的取消可以打断 dispose，
  让一个针对 `postgres` 的活跃服务器会话存活整个进程生命周期——
  这个泄漏无法自愈，因为下次启动走的是数据库不缺失的路径，
  永远不会重试释放。dispose 现在经过取消安全的
  `await_drained()` helper；首次启动成功时行为不变。([#5649])

- **技能：** 每用户技能安装的目录创建不再占用事件循环。
  `UserScopedSkillStorage.ainstall_skill_from_archive` 此前
  在任何实际工作派发之前就用阻塞的 `os.mkdir`
  在事件循环上创建每用户自定义目录，因此
  `POST /api/skills/install` 会卡住 Gateway 事件循环；
  既有的 blocking-IO 锚点没有覆盖到它，
  因为它只覆盖 host 作用域的基类。`mkdir` 现在与周围的解压和校验一样
  在工作线程上运行，锚点也覆盖了用户作用域路径。
  安装语义与磁盘上的布局不变。([#5650])

- **沙箱：** 在 e2b、OpenSandbox 与 BoxLite provider 中像
  `LocalSandbox` 那样对 `read_file` 的负数区间边界做钳制。
  此前负值会落入 Python 负索引切片：`start_line=-1`
  会静默返回文件末尾几行，`end_line=-1` 会返回截断的区间，
  而不是从第一行开始读取、返回空区间。工具层早已拒绝负数边界；
  直接使用 `Sandbox` 的调用方会踩中这一缺口。([#5655])

- **技能：** 让内置 Vercel 部署技能的包目录与其声明名称一致，
  并把部署命令指向真实挂载路径
  `/mnt/skills/public/vercel-deploy/scripts/deploy.sh`。
  该技能此前存放在 `vercel-deploy-claimable`，却以
  `/vercel-deploy` 激活，且其说明引用了 DeerFlow
  从不挂载的脚本路径，因此一次部署请求可能选中正确的技能，
  却拿到一条指向不存在文件的命令。([#5656])

- **前端：** 技能导出面板对显式为空的导出要求不再显示空白值。
  导出对话框此前用 `join(", ")` 格式化 `allowed-tools` 与
  `required-secrets`，显式空声明会渲染成空字符串，
  与省略声明无法区分——尽管二者策略语义不同；现在未声明显示为
  "Not declared"，显式为空显示为本地化的 "None"。([#5659])

- **沙箱：** 为 AIO `list_dir` 增加专属的目录级截止时间。
  目录列举此前在沙箱级锁下运行，仅有 600 秒无变化超时并继承 SDK
  传输预算，因此卡住的 relay 或僵死的 `find`
  可能让同一沙箱上的后续操作阻塞数分钟。在受支持的镜像上，远端
  `find` 现在带 60 秒服务端 `hard_timeout`，外面再套一个 65
  秒不重试的宿主级信封：`hard_timeout` 抛出 `TimeoutError` 并保持
  shell 代际可复用；结果不明时抛出 `OSError` 并将其隔离。
  未新增配置。([#5662])

- **运行时：** 在记忆 run 存储中，
  一次原子线程操作现在共享同一个变更位置。
  `create_thread_operation_atomic` 此前按行推进变更时钟，
  一次中断并替换会把被中断行与替换行落在两个 `change_seq` 值上，
  按 `(change_seq, run_id)` 翻页的 `list_changed`
  读取方可能只看到原子集合的一半；
  现在每个被认领的行和新行都携带同一位置，与 SQL 存储一致。
  无持久化数据库的默认部署选择的就是该存储。([#5663])

- **运行时：** 同步 checkpoint 变更现在跨取消排空。goal
  写入与回滚卸载会通过 `asyncio.to_thread()` 把同步 checkpointer
  移入线程执行，此前取消调用方只会停止等待，而 `put`、
  `put_writes` 或 `delete_thread` 工作线程仍在运行——
  调用方已观察到取消，变更却仍可能在之后提交。
  这些回退路径现在经由取消安全的 `await_drained()` helper 排空；
  读回退 `get_tuple` 仍可直接取消。([#5664])

- **智能体：** 智能体装配指纹现在会区分技能未声明与显式为空的
  `allowed-tools`。此前两种声明状态都哈希为空列表，把技能从旧的
  allow-all 切换为无业务工具策略时，
  运行时工具可用性变了而指纹不变；现在未声明的 `allowed_tools` 按
  `None` 哈希，显式 allowlist 仍保持为排序列表。Frontmatter
  解析与运行时工具策略均未改变。([#5669])

- **上传：** 删除文档时不再连带删除其转换生成的 Markdown
  伴生文件。`delete_file_safe` 此前会重新计算 `stem.md`，
  因此共享词干的两个文档（`a.docx`、`a.pdf`）
  在删除其中一个时会把另一个的转换文本一并删除——
  或者毁掉用户自己放在无关 `report.pdf` 旁的 `report.md`。
  `DELETE /api/threads/{id}/uploads/{filename}`
  现在只删除被请求的文件；孤立的伴生文件仍保留在列表中，
  可单独删除。API 形态与配置均无变化。([#5673])

- **沙箱：** 远端 `ls` 列举现在先剪除被忽略的条目，
  再应用列举上限。此前的 500 条上限先于忽略路径的剔除生效，
  依赖树可以填满整个窗口并把旁边的普通文件挤掉，
  返回列表有时只剩根目录；现在被忽略的后代在共享 `find` 命令内、
  `head` 之前剪除，深度与输出限制保持不变。([#5676])

- **持久化：** `database.postgres_schema` 现在也会作用于 DB
  后端自定义智能体与托管子智能体所用的同步 SQLAlchemy 存储。异步
  ORM 与 LangGraph 存储早已遵循所配置的 schema，但同步
  agent-store 查询会回退到 `public`，找不到应用表；连接 URL
  现在在保留既有 libpq 选项的同时追加 `search_path`。([#5678])

- **日志：** 所有非绝对路径的 Redirecting 槽位现在折叠为
  `/<redacted>`。#5225 的 URL 脱敏流程此前对不以 `/`
  开头的槽位原样保留，因此 `download?sign=…` 这类不带斜杠的相对
  `Location` 引用，以及仅含 query、仅含 fragment、network-path 与
  `data:` 的目标，会在 DEBUG 重定向日志中原样暴露签名 query；
  现在只有位置 0 处带 scheme 的目标才交给通用绝对 URL 流程处理，
  非 URL 的 `-> /path` 沙箱挂载箭头仍原样通过。([#5680])

- **渠道：** 钉钉入站文件被跳过时现在会记录日志，
  而不是静默丢弃附件。此前返回空内容的下载会不带任何日志地消失，
  与消息本就无附件无法区分；现在跳过时会输出一条中性的 guard
  日志并点名文件，与微信渠道的形态一致，准确原因仍由下载 helper
  内部记录。行为无变化。([#5683])

- **网关：** 就绪探针的连接关闭现在跨取消排空。`/health/ready`
  此前用裸的 `await connection.close()` 关闭 SQLite 与 PostgreSQL
  探针连接，teardown 期间的第二次取消可能将其打断，
  让探针在连接仍存活时返回，使数据库清理脱离请求生命周期；
  现在关闭经由取消安全的 `await_drained()` helper 排空。
  响应形态不变。([#5684])

- **日志：** 含空格的 Redirecting 槽位现在折叠为 `/<redacted>`。
  Round 15 此前对带 scheme 的槽位原样保留、交给通用绝对 URL 流程，
  但该流程的模式在空白处截断，因此形如
  `https://mirror.example/other page?sig=…`
  的槽位只会重写空格前的文本，把其余部分泄露进 DEBUG 日志；
  现在只有当槽位被一个不含空白的绝对 URL 完整填满时才原样保留，
  普通的绝对重定向对仍保留其 host。([#5687])

- **技能：** SkillScan 的 `secret-env-assignment` 规则重新报告绑定
  在普通语句赋值之外的密钥。#5648 引入的 AST 遍历此前只识别裸常量
  赋值，因此关键字实参（`connect(api_key="...")`）、参数默认值、海
  象运算符赋值、字面量拼接以及全常量 f-string 都能让硬编码凭据躲过
  HIGH 级别闸门。常量折叠改为迭代式：递归实现可能抛出
  `RecursionError`，而扫描器会把它记为按文件错误，丢弃该文件的全部
  发现。#5648 带来的精确性（注解、`os.getenv` 调用）保持不变。
  ([#5691])

- **社区工具：** Browserless `web_fetch` 现在像 `web_capture` 一样
  读取文档中声明的等待设置。`wait_for_timeout_ms` 改用宽容的
  `_as_int` 辅助函数解析，因此 `2s` 这类取值会回退到默认值，而不是
  让调用以 `invalid literal for int()` 失败；
  `wait_for_selector_timeout_ms` 则从工具配置读取，而非硬编码的
  `5000`（默认值不变，既有配置行为一致）。两个键现在均已在
  `config.example.yaml` 的 `web_fetch` 条目中补充文档。([#5702])

- **社区工具：** SearXNG 超过一页的 `max_results` 现在会被遵守。
  SearXNG API 没有 `limit` 参数，客户端此前发送了一个被忽略的
  `limit`，只请求第 1 页并从已截断的列表中切片——`max_results: 20`
  会静默只返回一页（默认 10 条）。`search` 现在逐页遍历 `pageno`
  并累积结果，直到达到上限、某页返回为空或某页没有新增内容（按 URL
  去重）为止，最多 5 页；无效的 `limit` 参数不再发送。默认的
  `max_results` 仍只需一次请求。([#5705])

- **沙箱：** 身份不明确的 AIO 会话创建现在既不能重放也不能执行。
  shell 与 bash 创建平面通过 pending/owned/absent/tombstoned 状态
  机跟踪每个尝试过的 id：超时、传输错误、5xx 响应与格式异常的
  HTTP-200 响应都会把该 id 标记为 tombstone——不在其上执行、不重放
  创建、仅做有边界的尽力清理且从不清除 tombstone——同时该平面上的新
  创建会被阻断。脏沙箱通过既有的 teardown 路径释放，而不是回到预热
  池；shell 的模糊不影响 bash 创建。([#5711])

- **模型：** 通过 Settings 添加的 DeepSeek 官方模型现在使用原生
  `PatchedChatDeepSeek` 适配器。托管 profile 及其连接探测此前总是
  构建 `ChatOpenAI`，导致添加 `deepseek-flash` 时连接测试以
  HTTP 400 `Thinking mode does not support this tool_choice` 失
  败，流式工具调用会丢弃 `reasoning_content`，并以
  `max_completion_tokens` 代替 DeepSeek 原生的 `max_tokens`。思考
  模式仅在受限的强制工具探测中被禁用——正常对话设置不受影响——且匹配
  仅限 `api.deepseek.com`，第三方兼容端点保持原行为。既有已保存的
  profile 无需目录迁移即自动获得该适配器。([#5718])

- **社区工具：** Browserless `web_fetch` 现在从工具配置读取
  `reject_resource_types` 与 `reject_request_pattern`。这两个参数
  此前只是声明并传给客户端，却始终被赋值为 `None`，因此配置的值被
  静默忽略，资源类型/请求模式拒绝——控制自托管 Browserless 渲染延迟
  与带宽的主要手段——根本无法开启。取值接受 YAML 列表或逗号分隔字符
  串；不可用的值会直接省略该参数而非发送。默认值不变，两个键均已在
  `config.example.yaml` 中补充文档。([#5719])

- **技能：** 自定义技能回滚路由不再在事件循环上读取技能的编辑历
  史。`POST /api/skills/custom/{skill_name}/rollback` 此前在请求路
  径中内联构造存储、探测存在性并解析
  `custom/.history/<name>.jsonl`，而每条历史记录都携带完整的旧版与
  新版技能内容，一次回滚就会让这次解析拖住 worker 上的所有其他 run
  与流。该工作现在移到工作线程执行，与相邻的历史处理器保持一致；状
  态码与响应结构不变，且路由已有 blocking-IO 锚点守护。([#5729])

- **MCP：** 持久 MCP 任务调用现在把连接建立与 MCP 初始化约束在与进
  入 session 相同的 `session_init_timeout` 截止时间内。该超时此前
  只在进入 session 上下文之后才开始计时，因此一个接受 HTTP 却从不
  发送 MCP endpoint 事件的 SSE server 会让调用无限等待。初始化成功
  后该截止时间即失效，改用既有的独立工具调用超时；`None` 仍可关闭
  初始化限制。([#5733])

- **技能：** `required-secrets[].optional` 现在必须是 YAML 布尔
  值。形如 `optional: "false"` 的带引号取值此前能通过 frontmatter
  校验，之后却按 Python 真值语义解析，于是 `bool("false")` 把必填
  密钥记录为可选，导致缺失密钥的诊断与导出的需求元数据出错。校验现
  在拒绝非布尔取值；对已挂载或历史技能，运行时解析器会失败关闭为
  `optional=False` 并给出警告（仅含取值类型与密钥名）。技能评审分
  析器将该形态标记为
  `structure.invalid-required-secrets-optional`。([#5738])

- **技能：** 技能评审提取资源引用时不再保留句末标点。句末的裸路径
  （如 “See references/setup.md.”）此前会连同尾部句号一起被提取，
  产生误报的 `resource.missing` 发现，并为真实文件制造一个虚假孤儿
  引用。提取的引用现在会剥掉尾部的 `.`、`?` 与 `!`，而
  `references/config.yaml` 这类真实的点号文件名与
  `references/v1.0.md` 这类链接目标保持完好。([#5739])

- **上传：** 分阶段上传的 `.part` 文件现在只在文档转换描述符释放后才删除。启用
  `uploads.auto_convert_documents` 时，提交环节会在转换仍持有已打开描述符的情况下先行
  删除分阶段文件，因此在 Windows 上所有可转换的上传（PDF/DOCX/PPTX/XLSX）都会以
  `WinError 32`（500）失败，而 POSIX 上只是被静默容忍。分阶段文件名现在随描述符的释放
  在同一轮清理中移除；中止路径的清理改为尽力而为，避免二次删除失败掩盖原始错误。([#5740])

- **composer：** IME 组合中的 Enter 不再触发斜杠技能目录。主输入框的联想处理器缺少兄弟
  调用点都有的 `isIMEComposing` 守卫，因此在 IME 激活且 `/` 目录打开时，用于提交 CJK
  组合内容的 Enter 会被当作选中高亮技能，正在输入的文本随之丢失。被 IME 消费的按键现在
  落入正常的提交路径；普通 Enter 仍选中高亮技能。([#5741])

- **沙箱：** BoxLite 的同步桥接等待超时后，其提交到事件循环的任务现在会被取消。
  `run_coroutine_threadsafe(...).result(timeout)` 向调用方抛出异常，却让已提交的协程
  继续在私有事件循环上运行，沙箱可能在操作已被上报为超时之后仍在变更状态或持有 acquire
  所有权；现在会先取消未完成的 future 再重新抛出超时，已完成的 future 则保持不动。
  ([#5748])

- **MCP：** 仅当生效的 MCP 配置真正变化时才使 MCP 工具缓存失效。此前失效逻辑以整个
  `extensions_config.json` 的签名为准，切换一个无关的技能也会重建缓存工具并退役所有
  stdio 连接池会话。缓存现在对比已启用服务器解析后设置的快照（按声明顺序）与全局
  `mcpInterceptors`，只有发生变化才退役；当没有启用任何服务器时，非初始化的刷新会清理
  过期状态而不引入额外发现开销；配置损坏时的错误日志也不再输出已解析的凭据。([#5750])

- **网关：** 请求被取消时，artifact 更新现在会先完成再释放所有权。取消
  `PUT /api/threads/{thread_id}/artifacts/{path}` 会在线程操作预留与沙箱租约尚未完成
  非挂载远程同步的情况下被拆除，导致远端与主机副本字节不一致，也让后续工作与被放弃的
  变更重叠。完整的远程同步/本地替换事务现在会先完成排空再释放所有权，回滚语义保持不变，
  主提交失败会先记录日志再回滚。([#5755])

- **上传：** 分阶段上传清理失败时保留原始 link 错误。在转换描述符尚未关闭的 link 提交
  失败场景中，Windows 会以共享冲突拒绝错误处理器中的 unlink，这个次要错误顶替了真正的
  端点错误；通用 link 失败路径现在遵守 `unlink_staged=False`，所有分阶段清理均为尽力
  而为。link 成功之后的清理失败也不再对已发布的目标返回 500。([#5756])

- **运行时：** 调用方被取消时，数据库 provider 上下文退出会先完成再传播。异步
  SQLite/PostgreSQL checkpointer 与 Store provider 使用裸 `async with`，若取消恰好在
  后端 `__aexit__()` 阻塞时到达，退出本身会被取消，provider 在数据库/连接池清理不完整的
  情况下结束——六条 provider 路径全部如此。新增的 `drained_async_context()` 辅助函数在
  把退出排空至完成的同时保留异常与抑制语义。([#5757])

- **渠道：** Buzz 已读事件存储路径的解析移出事件循环。`ChannelService._start_channel`
  内联构造默认 `seen_event_store_path`，在 `POST /api/channels/{name}/restart` 可达的
  路径上于事件循环内解引用 `Paths.base_dir`（一次 `realpath`）；解析现在与其他步骤一起
  放入工作线程，并有 blocking-IO 锚点将其固定在严格门禁之下。([#5759])

- **沙箱：** AIO 沙箱 acquire 锁路径的解析移出事件循环。
  `_discover_or_create_with_lock_async` 把 acquire 的每一步都放到了线程中，唯独内联的
  锁文件路径构造没有，它在每次沙箱工具调用的热路径上解引用 `Paths.base_dir`（一次
  `realpath`）；解析现在并入周边步骤一起在工作线程执行，兄弟的 ownership-publish 锚点
  也重新覆盖生产路径层。([#5760])

- **threads：** LangGraph 运行被拒绝时不再留下孤儿会话。独立 run 准入会在 LangGraph
  复核 assistant 归属前预创建缺失的线程，因此对他人非系统 assistant 发起的运行虽按预期
  返回 404，却已经持久化了一个属于调用者的空闲线程。准入现在在 `Threads.put` 之前校验
  assistant 的服务端来源（期间暂时清除环境中的认证上下文）；普通用户仍可为注册的系统
  assistant 隐式创建线程。([#5762])

- **setup：** pre-commit 钩子改经 `uv` 运行，`make install` 在 uv 的工具 bin 目录不在
  PATH 上时不再失败；Node.js 前置检查也变得可操作：nvm 用户会得到安装命令，其他用户会
  得到官方下载页链接。([#5767])

- **调度器：** 在 SQLite 写锁之下读取派发租约的属主。`release_dispatch_lease` 是唯一
  绕过 `_lock_task` 的写路径，而 SQLite 会忽略 `FOR UPDATE`，其守卫判断的是过期快照：
  落在派发窗口内的暂停可能被覆盖，任务保持 `enabled` 并再次触发，即使 API 已经确认了暂停。
  读取现在先取写锁；PostgreSQL 行为不变。([#5777])

- **utils：** 初始化 `Article.url`，`to_message()` 对包含图片的页面不再抛出
  `AttributeError`。`ReadabilityExtractor` 此前从不向 `Article` 传入页面 URL，经
  `urljoin(self.url, …)` 解析相对图片地址时必然崩溃；该属性现在默认为 `""`，抽取器会
  传入真实 URL。([#5785])

- **工具：** DDG 网页搜索的结果上限现在会从环境变量做类型强制转换。
  `max_results: $DDG_MAX_RESULTS` 此前保留替换后的字符串，
  DDGS 9.14.1 在为其 worker 定容时抛出 `TypeError`，
  搜索包装层把每次查询都上报为 `No results found`。配置的上限现在
  接受数字字符串；非法或非正值记录警告并回退到默认值 5，
  整数配置、默认值以及"配置优先于调用参数"的次序均保持不变。
  ([#5792])

- **网关：** 空白的 `GATEWAY_HOST` 或 `GATEWAY_PORT` 现在视为未设置。
  compose 文件中的 `GATEWAY_PORT=`（或 `PORT` 未设置时的
  `GATEWAY_PORT=${PORT}`）会把空字符串交给 `int()`，让 Gateway 在
  uvicorn 绑定端口之前的导入阶段就崩溃。空白值现在回退到声明的默认
  值（`0.0.0.0` / `8001`）；`GATEWAY_PORT=0` 仍会向操作系统申请空闲
  端口，所有非空值的解析与之前完全一致。([#5801])

- **渠道：** 渠道运行时配置现在以 UTF-8 持久化。该存储读取 JSON 时
  用 UTF-8，写临时文件时却使用主机默认编码且
  `ensure_ascii=False`，因此在非 UTF-8 主机（CP1252、GBK）上，
  非 ASCII 取值——例如配置的 Buzz 中继 URL——可能保存失败，
  或写成存储自身无法读回的字节。临时写入现在显式指定 UTF-8；
  原子替换、加锁与 chmod 行为不变，旧编码文件不做迁移。([#5803])

- **setup：** `make setup-sandbox` 现在接受 Apple Container 的成功
  镜像拉取。在安装了 Apple Container 但没有 Docker 的 macOS 上，
  脚本此前会在镜像已经拉取成功之后，继续落入 Docker 可用性检查并以
  "Neither Docker nor Apple Container is available" 退出 1。
  Apple Container 独立完成的拉取现在计为成功并继续输出默认镜像
  提示；Docker 的行为——包括 Apple Container 失败后的回退——保持
  不变。([#5804])

- **运行时：** 智能体流的拆除现在能在反复取消下保持存活。
  `close_agent_stream()` 此前在调用方任务中 await
  `stream.aclose()`，拆除期间的第二次 `Task.cancel()` 会把关闭本身
  取消，让调用方放弃释放 graph、provider、沙箱与工具资源；
  来自关闭自身的 `CancelledError` 还会让损坏的关闭看起来像被中断
  而非失败。关闭现在在专用的 shielded 任务中运行，
  调用方的第一次取消被推迟到关闭完成之后，
  来自流自身的关闭取消则上报为关闭失败，使 run 以失败终态收场。
  ([#5806])

- **工具：** DDG 图片搜索套用 #5792 的数字字符串强制转换。
  `image_search_tool` 此前把环境变量替换出的 `max_results`
  字符串直接交给 DDGS，后者在为 worker 定容时抛出 `TypeError`，
  因此 `max_results: $IMAGE_MAX_RESULTS` 会让每次查询都返回
  `No images found`；`0` 会移除上限，负值则截断结果。
  数字字符串现在可以工作，非法、零或负值会警告并回退到 5，
  整数配置与默认值保持不变。([#5807])

- **client：** 恢复的内嵌客户端流不再重放之前的回合。
  在线程恢复后，`DeerFlowClient.stream()` 此前会把更早回合的消息
  增量（包括工具结果）重新发进 `messages-tuple` 事件，并把它们的
  token 计入 `end.usage`，虚增了每回合用量。历史消息仍保留在
  `values` 全量状态快照中，但会被排除在当前回合的增量与用量之外，
  以当前用户消息上的每 run `run_id` 为边界；Gateway SSE 不受影响。
  ([#5811])

- **持久化：** postgres schema 建立连接的退出现在跨取消排空。
  `_ensure_postgres_schema_with_pool` 此前仍用裸 `async with`
  获取连接，调用方的取消若在连接 `__aexit__` 阻塞时到达，
  会打断退出本身，连接从此不再归还连接池，随后被排空的 teardown
  会带着一个仍被占用的连接关闭。该连接现在与其余 checkpointer
  provider 一样经过 `drained_async_context()`；正常路径行为不变。
  ([#5812])

- **MCP：** 裸文件名关联流程不再破坏反斜杠路径。stdio MCP 调用创建
  `page.yml` 之后，结果中提到的 `C:\outside\page.yml` 的 basename
  会被改写为指向新的工作区文件，因为该流程把反斜杠当作裸文件名的
  边界。反斜杠现在在关联名的两侧都作为路径分隔符处理，
  真正的裸文件名仍能解析，而未解析的 Windows、UNC 或相对路径中的
  名称保持原样。([#5815])

- **MCP：** MCP 文本结果中含空格的生成文件路径现在能被解析。
  名为 `artifact with space.txt` 的文件此前在自由文本工具结果中
  保留其绝对主机路径，后续的 `read_file` 以 `Permission denied`
  失败，因为空白让完整文件名对 token 匹配器不可见。
  含空白的绝对路径与工作区相对路径现在都会与该调用创建的文件关联，
  并在当前线程的 user-data 目录树内校验；树外路径与有歧义的后缀
  保持原样。([#5819])

- **中间件：** `ThreadDataMiddleware` 现在保留 human 消息的元数据。
  追加 run 元数据此前会从碎片重建最后一条 `HumanMessage`，
  静默丢弃未复制的字段（如 `response_metadata`）；中间件现在复制
  既有消息，只更新其默认名称与 `additional_kwargs`。([#5823])

- **上传：** 文档转换的 `stat()` 与 Markdown 回写不再占用事件循环。
  `convert_file_to_markdown` 此前虽把转换本身卸载到了线程，
  却仍在事件循环上执行大小检查的 `stat()` 与转换后 Markdown 的
  多兆字节 `write_text`，阻塞大文档的上传摄取。两者现在都经由共享的
  `run_file_io` 线程池；小文件内联转换的阈值不变。([#5830])

- **MCP：** 初始化本身抛错时，惰性 MCP 工具发现现在只运行一次。
  `get_cached_mcp_tools()` 里针对无事件循环的
  `except RuntimeError` 回退把发现自身的错误也一并捕获：没有
  运行中的循环时，一次失败的调用会拉起每一个 stdio server 并
  重复获取两次 OAuth token——由于失败的初始化从不把缓存标记为
  已初始化，之后的每次调用都会重演；而在运行中的循环里，日志
  会把真实原因埋在
  "asyncio.run() cannot be called from a running event loop"
  之下。现在初始化恰好驱动一次并记录真实失败；出错仍返回
  `[]` 且缓存保持未初始化，留待下次重试。([#5836])

- **配置：** `request_admission` 的整数字段现在支持 `$VAR` 替换。
  `requests_per_minute` 与 `max_queue_size` 声明为 `strict=True`，
  `true` 与 `60.0` 仍会被拒绝，但像 `requests_per_minute: $RPM`
  这样的环境变量替换会以字符串 `"60"` 到达，使整个 `config.yaml`
  加载以 `int_type` 失败——保存在环境中的配额根本无法为模型
  设定节奏。现在一个 `BeforeValidator` 会在严格检查之前把纯
  十进制字符串转换为 `int`；布尔、浮点、`"60.0"`、空值与非数值
  仍被拒绝，`gt=0` 保持不变。([#5838])

- **工具：** 调用 SDK 之前先对 Exa 配置的结果上限做类型强制转换。
  `$VAR` 替换解析出来是字符串，因此
  `max_results: $EXA_MAX_RESULTS` 会让每次 `web_search` 调用失败
  ——exa-py 拒绝字符串形式的 `num_results`——
  `contents_max_characters` 也会以 `"maxCharacters": "1000"`
  发出。现在两者都会被解析为整数（仅接受非布尔整数或整数形式
  的字符串）；空白、非数值、带小数、布尔、零或负值会记录警告
  并回退到默认值（5 与 1000），而不是让搜索失败，与 DDG、
  SearXNG provider 保持一致。([#5839])

- **网关：** 空白的 `GATEWAY_WORKERS` 与空白的 Lark broker
  端口或超时现在视为未设置，扩展了 #5801 的空白环境变量规则。
  微信扫码登录守卫中的 `int("")` 会把空白的
  `GATEWAY_WORKERS`（如 `-e GATEWAY_WORKERS=`）在每条 QR 路由上
  变成 503 "requires a single Gateway worker"，尽管 Gateway
  实际只运行一个 worker；空白的 `DEERFLOW_LARK_BROKER_PORT`/
  `_TIMEOUT` 则会让 Lark broker 在启动时中止。守卫现在读取
  `GATEWAY_WORKERS or WEB_CONCURRENCY or "1"`，对多 worker
  或非数值仍然 fail-closed；broker 则回退到自身默认值。
  ([#5840])

- **技能：** 技能评审的资源图现在会从 code-span 资源引用中
  剥离章节锚点。Markdown 链接目标此前已在解析前丢弃
  `#fragment`，但形如 `references/faq.md#pricing` 的
  code-span 引用会保留锚点、按字面路径解析，即使文件确实
  存在且被引用，也会抛出误报的 `resource.missing` 警告。
  code-span token 现在以同样方式切分 fragment 并去掉尾部
  句读标点；`references/v1.0.md#notes` 这类带点的文件名会
  保留其扩展名中的点。([#5841])

- **技能：** 技能评审的 Markdown 链接扫描在对抗性输入下保持线性。
  提取器曾对每个候选 opener 重复扫描同一目标串，一长串未闭合的 `[`
  或 `](` 密集的非法目标都会让评审退化为平方复杂度——#5714 在 256 KiB
  的 `[` 下实测 19 秒，而资源图会扫描每个 text 成员，
  `PackageLimits.max_file_bytes` 为 64 MiB，单个大 SKILL.md 完全在影响
  范围内。扫描现在只遍历一次候选 opener，经与基准正则的差分 fuzz 验证，
  与 `finditer` 完全一致；已匹配区间改按位置清除，不再使用
  `str.replace`，避免误删后方相同的文本。([#5884])

- **配置：** 配置缓存签名的应是它实际解析的字节，而不是
  第二次读取。app-config 加载器此前打开 `config.yaml` 两次
  ——先解析一次，再对一次全新的读取做哈希来记录
  `(mtime, size, sha256)` 签名——若一次写入恰好落在两次读取
  之间，旧内容就会带着新签名被缓存，`get_app_config()`
  从此不再重载，静默供应过期的配置，直到某次后续编辑。加载
  器现在通过共享的 `file_signature.read_config_with_signature()`
  helper 只读取一次，并对返回的字节精确签名；竞态编辑最多
  只多付出一次重载。([#5848])

- **开发：** 当同级 worktree 的路径包含空格时，`make stop` / `make dev` 现在也能回收它占用的
  开发端口。`serve.sh` 用 `awk '{print $2}'` 解析 `git worktree list --porcelain` 来构建
  worktree 根目录列表，而该输出中的路径不加引号，因此 `.../deer flow two` 被记录成了
  `.../deer`；从那个 worktree 启动的 Gateway 或前端永远不会被识别为 deer-flow 的进程，
  启动会以“端口已被占用”中止。现在会保留整条路径。([#5856])

- **上传：** 运行消息元数据中格式错误的 `files[*].size` 不再导致整个运行失败。
  `UploadsMiddleware` 对客户端提供的文件条目的其他字段都做了容错校验，唯独把 `size` 直接交给
  `int()`，因此 `"abc"` 或列表这样的值会在调用模型之前从 `before_agent` 抛出——而且由于该条目
  会被原样带入，之后每次编辑或重新生成这条消息都会再次失败。该字段只用于 `<current_uploads>`
  里的可读大小；现在无法使用的值会回退为 `0`，与缺失时一致，数字字符串仍然有效。([#5855])

- **发布：** 版本升级不再把 `backend/uv.lock` 落下。`scripts/bump_version.sh` 会改写
  `backend/pyproject.toml`、`frontend/package.json` 与 Helm chart，但 lockfile 同样记录了
  根包自身的版本（uv 保留其 PEP 440 形式，因此 `2.1.0-rc0` 存为 `2.1.0rc0`），于是文档给出的
  发布步骤产出的提交会被 lock 相关 CI 拦下：`uv lock --check` 判其过期，`uv sync --locked`
  也会拒绝该工作区；装了 pre-commit 时还会更早在 `uv-lock-check` 钩子上失败。现在该脚本会用
  `uv lock` 刷新 lockfile，并在缺少 `uv` 时于修改任何文件之前退出，而不是留下一个只改一半的
  工作区。实际改动仅涉及根包的那一行版本号。([#5859])

- **沙箱：** `glob` 与 `grep` 不再在搜索根目录（或其任一祖先目录）命中忽略模式（如 `build`、
  `dist`、`logs`、`node_modules`、`coverage`、`target`）时返回空结果。此前各远端沙箱把
  `should_ignore_path` 用在**绝对路径**上，而该函数会检查路径的每一段，于是树上任意位置的忽略名
  都会把整份结果隐藏，智能体刚 `ls` 出来的目录却被搜索告知“无匹配”。现在忽略模式按**搜索根的
  相对路径**生效，与 `list_dir` 已有的做法一致：忽略名依然隐藏自己的子孙目录，但以被忽略目录
  为根、或位于被忽略祖先之下的搜索会正常返回其内容。([#5667])

- **sandbox：** HTTP 上传路由获取的临时 sandbox 租约现在会释放。在
  remote/provisioner 部署中，`POST /api/threads/{id}/uploads` 会临时获取线
  程 sandbox 以把上传文件同步进非挂载 sandbox，但该租约从不释放——成
  功、413 与失败路径都一样；飞书文件同步也是同样的不释放模式，导致被获
  取的 sandbox（一个 Pod 加 NodePort Service）永远回不到 warm pool。两条
  路径现在都会在同步后释放，且只有最后一个持有者退出时才会把 sandbox 放
  回 warm pool：同一线程已有活跃 run 的 sandbox 时，释放临时租约只减少计
  数，不会把使用中的 sandbox 停进 warm pool。([#3261])

- **frontend：** 初始 run 创建请求在结果不明确的失败后不再重试。LangGraph
  SDK 默认会对失败的 HTTP 请求重试，而 `POST /runs/stream` 并非幂等：后端
  已接受请求之后，中间层仍可能返回 `504` 之类含糊的网关错误，重试就会把
  同一个 run 创建两次，重复用户可见的工作。现在 run 创建以禁用重试的方
  式发出；读取、显式 join stream 以及 SSE 恢复——对服务器提供的
  `Location` 发出携带 `Last-Event-ID` 游标的 `GET`——仍保留正常重试行
  为。([#4725])

- **gateway：** stream bridge 故障不再被当成客户端断开而取消健康的 run。
  两个创建者侧消费方——SSE `POST /runs/stream` 响应与 `POST /wait`——
  此前都在无条件的 `finally` 中应用创建者的 `on_disconnect` 策略（取消），
  于是 `StreamBridge.subscribe()` 的任何退出，包括基础设施异常或订阅在终
  止事件前耗尽，都会被视作客户端断开，可能取消仍在运行的 agent。该策略
  现在只作用于真实观测到的断开（`request.is_disconnected()`、SSE 生成器
  关闭、请求任务被取消）；bridge 异常原样传播且不取消 run，订阅提前耗尽
  则抛出服务器错误。([#5623])

- **logging：** 对 urllib3 "Failed to parse headers" 警告中携带凭据的头部
  值做脱敏。该转储包含第一条畸形行之后的原始头部块，而
  `UrlRedactionFilter` 没有任何一轮能匹配到它，于是 `Set-Cookie`/
  `Authorization`/`WWW-Authenticate`/`Location` 的值原样进入日志——还出
  现两次，因为 `exc_info` 的 traceback 会重复它们。新增的脱敏轮以
  urllib3 自身的字面量为门控，按转储的逻辑换行拆分后仅折叠携带凭据的字
  段值，保留字段名与非敏感字段，日志仍能说明失败原因；异常文本经预置的
  `exc_text` 走相同流程，`JsonTraceFormatter` 也改为遵循 `exc_text` 而不
  是自行渲染异常（此前 `logging.enhance.format=json` 模式下泄漏依旧）。
  ([#5752])

- **uploads：** 上传暂存辅助函数 `_link_staged_no_overwrite` 的链接失败清
  理分支不再删除调用者仍持有的暂存名。该分支此前硬性执行 `os.unlink()`
  且只容忍 `FileNotFoundError`；在转换路径（`unlink_staged=False`）上调
  用者仍持有暂存 inode 的描述符，Windows 上删除会抛出 `PermissionError`，
  覆盖掉调用者需要看到的原始 `os.link` 失败，并遗留 `.part` 文件。现在只
  有本调用拥有该名字时才会通过尽力而为的 `_remove_staged_file` 删除，删
  除失败也绝不会掩盖链接错误；`unlink_staged=False` 时由调用者经
  `_abort_upload_temp` 自行清理。([#5763])

- **事件：** 取消后的 JSONL 快照不再在文件扫描仍在进行时释放每线程写锁。
  `find_latest_ai_message_run_ids()` 会在每线程写锁内做一次完整的 thread-log
  读取，但扫描此前通过裸 `await asyncio.to_thread(...)` 执行：取消只会取消
  等待方，`_read_thread_events()` 还在读文件时锁就已释放，写入方可能在快照
  中途进入。现在扫描作为任务（名称 `jsonl-snapshot:{thread_id}`）经由
  `_await_owned_task()` 辅助函数排空完成后才释放锁；第一次调用者
  `CancelledError` 仍是主结果，读取失败会作为其原因链式保留。([#5795])

- **沙箱：** 调用者被取消时，AIO 跨进程 flock 现在会等其生命周期 worker 结束后才
  释放。`_discover_or_create_with_lock_async()` 此前通过裸 `asyncio.to_thread()`
  执行发现、注册与创建——取消只会取消等待方，worker 仍在变更沙箱生命周期时
  flock 就已释放，另一个进程可以进入同一 discover/create 临界区。锁内的同步
  步骤现在经由 `run_sync_lifecycle_operation()` 排空，整个异步创建包在
  `await_drained()` 中运行以便新建沙箱仍能完成就绪与注册，flock 本身改为可
  取消的非阻塞重试，被取消的等待者可以立即退出。([#5820])

- **Helm：** chart 现在可以把可选的 lark-cli 沙箱运行时镜像传给 provisioner。
  provisioner 会读取 `LARK_CLI_INIT_IMAGE` 与 `LARK_CLI_BROKER_IMAGE`，Compose 与
  根 README 也都写了这两个变量，但 chart 没有对应的 value——照着 README 操作的
  Helm 用户无从设置，沙箱会静默地不带 `lark-cli` 启动，直到沙箱内报
  `command not found` 才暴露。新增 value `provisioner.larkCliInitImage` 与
  `provisioner.larkCliBrokerImage`（broker 优先于 init）仅在设置时才在
  provisioner Deployment 上渲染对应环境变量；保持未设置则完全不渲染，既有发布
  的 Pod spec 渲染结果不变。([#5835])

- **Tenki：** 通过环境引用配置的 `sticky`（例如 `sandbox.sticky: $TENKI_STICKY`
  配合 `TENKI_STICKY=false`）不再意外开启主机绑定。环境替换后该字段仍是字符
  串，原先的 `bool(...)` 转换会把任何非空字符串——`false`、`0`、`off`、
  `no`——当作 `True` 传给 `Client.create`，等于让 provider 开着运维者已关闭
  的粘性。现在改用 Pydantic 的布尔校验器解析：大小写不敏感的
  `false`/`0`/`off`/`no` 关闭绑定，`true`/`1`/`on`/`yes` 开启，省略或
  `null` 保持关闭，YAML 原生布尔值不受影响，非法值在 provider 初始化时直接
  报错。([#5849])

- **配置：** `stream_bridge.recovered_stream_cleanup_delay_seconds` 现在与受
  控的同级字段 `heartbeat_interval_seconds` 一样，在加载时拒绝布尔值、非有
  限数值及超过 86400 的取值。该字段此前只有 `ge=0`，手改的 `config.yaml` 写
  `…: true` 会被静默转成 1.0（重连宽限窗口缩到 1 秒），`…: .inf` 或 `1e30`
  则被原样接受——END 之后的清理任务会一直休眠，孤儿 run 的 Redis stream
  只能等滚动的 `stream_ttl_seconds`（默认 86400）过期，而不是按配置的宽限
  时间删除。`0` 仍然有效（END 发布后立即删除），文档默认值 60 不变。
  ([#5850])

- **社区工具：** 当 `config.yaml` 里的 `max_results` 是布尔值或小数时，DDG
  `web_search` 现在会告警并回退到默认的 5 条结果——README 早已如此约定，
  `image_search` 自 #5807 起也是这个行为。`web_search` 的
  `_coerce_max_results` 直接走 `int()`，会把 `3.5` 截成 3、把 `true` 当成
  1，结果集被悄悄缩小而没有任何非法配置提示。`4.0` 这类整数值浮点和数字字
  符串的行为不变。([#5852])

- **LLM：** `strip_think_blocks()` 在模型文本包含大量未闭合 `<think>` 标签时不再出现平方
  级变慢。该辅助函数负责清理用于 goal 评估、建议和输入润色的模型文本，原先的完整块
  正则会在每个开标签处重试剩余后缀，12,000 个重复 `<think>` 标签约需 3.1 秒且开销仍在
  增长。现在一次前向扫描同时处理开/闭标签，每个匹配块只消费一次，并在第一个未闭合
  的开标签处停止；大小写不敏感匹配、开标签属性、闭合 `>` 前的空白以及两种
  `truncate_unclosed` 模式均保持不变。([#5854])

- **沙箱：** 只存在分类挂载时，`ls /mnt/skills` 不再报 "Directory not found"。
  默认技能投影下 provider 挂载的是 `/mnt/skills/public`、`custom`、`legacy` 与
  `integrations` 四个分类，并没有 `/mnt/skills` 根目录本身的映射，因此
  `LocalSandbox.list_dir` 会把根目录解析成字面宿主路径，宿主扫描在虚拟子目录
  叠加逻辑得以列出分类之前就抛出 `FileNotFoundError`。现在当请求的容器路径内
  至少挂载了一个映射时，`list_dir` 会把宿主路径缺失视为空列表，由叠加逻辑列出
  四个分类；内部没有任何挂载的路径仍照旧抛出 `FileNotFoundError`。([#5857])

- **示例：** Jev 抓取内容筛查示例不再让行为异常的筛查端点或特殊部署绕过其 fail-open 与
  数据外发保证。深度嵌套的应答体（`RecursionError`）或超大的 `noul` 整数
  （`OverflowError`）此前会逃出 fail-open 路径，并在逐消息任务组中取消其他消息的筛查
  请求、丢掉该工具调用的全部标记；现在解析在 fail-open 块内进行，两类错误都会被兜住。
  16 KiB 响应上限此前按解码后字节计数，压缩应答会先膨胀超限；请求现在携带
  `Accept-Encoding: identity` 并拒绝编码响应。纯 HTTP 的 loopback 端点（校验器允许的
  唯一纯 HTTP 形式）此前会跟随 `HTTP_PROXY` 和 `ALL_PROXY`，把 bearer key 和摘要以
  明文发给代理；这类端点现在以 `trust_env=False` 构建客户端，HTTPS 端点保留代理
  设置。根 README 也不再声称摘要总是做 PII 脱敏：它会经过净化，仅在启用
  `pii_redaction` 时才脱敏。([#5858])

- **调度器：** 一个调度器迟到的完成写入不再会覆盖另一个调度器对同一 run 的新鲜认领。
  `ScheduledTaskRunRepository.update_status` 此前先用普通 `session.get` 读行，再据此
  校验 `expected_lease_owner`（及 `protect_terminal` 回填）：当过期的 launch 租约被
  重新入队并被另一个调度器认领（`lease_owner=B`）后，第一个调度器受旧数据守护的迟到
  写入仍能通过校验，清掉 B 的租约 fencing 并把 `launching` 状态覆盖为 `failed`。现在
  会先取父任务的写锁再重读该行——与本仓库其他变更路径相同的 task → run 锁顺序——并加
  `populate_existing=True` 避免 identity map 返回加锁前的旧行；Postgres 侧相应增加
  `FOR UPDATE` 行读取。([#5860])

- **工具：** 绑定后的 `task` 或 `batch_task` 工具现在经绑定运行时自己的提交
  器与执行容量执行同步调用，而不是落到进程级全局兜底。`get_available_tools`
  会就地为共享工具单例包一层同步 `func`，但 `bind_task_tool` 与
  `_bind_batch_tool` 只重绑副本的 `coroutine`，因此每个副本继承的是围绕未绑
  定协程的同步包装：其同步路径要么落到进程级全局提交器（正是绑定契约排除的
  兜底），要么在从未同步包装过单例的全新进程里抛出 `NotImplementedError`。
  两个绑定函数现在都会用同一个 `make_sync_tool_wrapper` 重绑 `func`，绑定副
  本的两条调用路径因此都执行绑定后的协程。([#5861])

- **模型：** token 字段不是字符串的 CLI 凭据文件不再被当作有效凭据加载。
  `credential_loader.py` 的加载器此前校验了容器字段、`expiresAt` 与 Codex
  的 `account_id`，却没校验 token 本身：手改或脚本改写的文件里
  `accessToken`/`access_token` 写成数字、列表或对象也能通过真值检查——来自
  `$CLAUDE_CODE_CREDENTIALS_PATH` 的坏 Claude override 会遮蔽有效的
  `~/.claude/.credentials.json` 回退，坏 Codex token 则被拼进
  `Authorization: Bearer …` 请求头，最后以一个莫名其妙的 401 暴露。现在这
  类 token 会被跳过（字符串会去除首尾空白，空白视为缺失），非字符串的
  `refreshToken` 与 `account_id` 一样降级为空。([#5864])

- **MCP：** 在启用 `user_auth` 的 HTTP/SSE 服务器上，持久化 MCP 任务的状态与
  取消调用现在以任务记录的归属用户完成鉴权。此前任务在已鉴权的 Agent 回合内
  提交成功，后台调用却全部失败：`McpTaskToolCaller` 没有把存储的 owner 提供给
  凭证拦截器，缺少运行中的请求上下文时凭证选择落到 `default`，任务服务只会重
  试这一鉴权失败而不读取远端任务状态，从 SQL 重建的服务同样失败。现在启用
  `user_auth` 的后台 HTTP/SSE 调用会通过既有 user ContextVar 绑定一个仅含 ID
  的 owner，并在 `finally` 中恢复原上下文；提交、stdio 及未启用 `user_auth`
  的调用保持原上下文，并发 owner 互相隔离，后台调用也仍不触碰
  `headers_from_context` 的请求密钥。([#5870])

- **智能体：** 循环检测不再把分页或内容变化的通用工具调用误判为重复。此前的
  调用键只保留第一个显著参数（`path`/`url`/`query`/`command` 等），MCP `fetch`
  用 `start_index` 续页、用 `page` 翻页的搜索、或 `list_uploaded_files` 跟随
  `cursor` 都会折叠成同一个键，第五个不同调用就以 `stop_reason=loop_capped`
  硬性终止运行。现在键由全部参数构成；只有 `bash`/`ls`/`glob`/`grep` 的叙述性
  `description` 字段仍被排除（改写它依然无法绕过检测），其他工具的
  `description` 因可能是操作载荷而继续参与键值。([#5872])

- **中间件：** 输入净化不再丢掉被净化用户消息上的元数据。
  `InputSanitizationMiddleware` 之前用四个选定字段重建净化后的
  `HumanMessage`，content/id/name/`additional_kwargs` 之外的任何字段——尤
  其是携带网关来源的 `response_metadata`——在文本与多模态两条路径上都会被
  丢弃。现在从原消息复制、只替换 `content` 与 `additional_kwargs`，元数据、
  标识字段和消息子类都得以保留，原始请求消息仍保持不变。([#5875])

- **社区集成：** `config.yaml` 中的 InfoQuest 超时配置现在会同类搜索/抓取提供方一样先做
  归一化。`deerflow.community.infoquest.tools` 此前把五个文档化的数值选项（`timeout`、
  `fetch_time`、`navigation_timeout`、`search_time_range`、`image_search_time_range`）
  未经校验直接传给 `InfoQuestClient`，而 `$VAR` 引用会从环境变量原样替换——
  `timeout: $FETCH_TIMEOUT` 因此以字符串抵达，客户端的 `> 0` 比较抛出 `TypeError`，
  使 `web_fetch`、`web_search` 或 `image_search` 整体失败，错误信息还指向客户端而非
  配置键。现在这些值先经过一步强制转换：整数、整数值浮点数或整数形式的字符串按配置
  生效；布尔值、小数、空白/非数字字符串或 `None` 回退到文档默认的 `-1`（该过滤禁用）
  并记录一条点名配置键的警告。已经合法的整数配置产生的请求逐字节不变。([#5883])

- **沙箱：** AIO acquire 中已启动的 worker 现在会在同键序列化器释放前结束，即使
  调用者已被取消。在按 `(user_id, thread_id)` 序列化的区域里，进程内缓存复用与
  warm pool 回收此前是裸 `asyncio.to_thread()` 调用——取消会在 worker 仍在运行
  时释放作用域，同一 user/thread 的重试 acquire 可能与之重叠。这两步现在经由
  一个辅助函数执行：仍在排队的工作会被取消（与旧行为一致），但已启动的 worker
  会保留序列化器所有权并在反复取消下排空；flock 等待、就绪轮询与 skills 投影
  步骤仍保持可取消。([#5888])

- **技能：** 托管集成技能的发现现在在每个技能包边界处停止下钻。与公开和自定义技能加载
  器不同，集成目录遍历在找到 `SKILL.md` 后仍会继续深入，导致自带 `SKILL.md` 的嵌套
  评测夹具可能成为运行时技能——若 frontmatter 名称与公开技能相同，还会把它顶替掉。
  自身没有 `SKILL.md` 的 provider 与命名空间目录仍会正常暴露其嵌套技能。([#5890])

- **模型：** 开启 prompt caching 的 Claude 会话在几轮之后不再因 HTTP 400 而
  无法继续。`ClaudeChatModel._apply_prompt_caching` 之前把 `cache_control`
  标记直接写进请求与线程共享的 block——langchain-anthropic 对 Claude 原生
  block（带 `source` 的图片或文档、搜索结果）按引用传递——标记因此随消息
  一起被 checkpoint，从第三轮起每个请求都超出 Anthropic 的四个断点上限，
  线程再也无法恢复。现在标记写在副本上，且每个请求都会先剥掉已存在的标记
  （无论缓存开闭），checkpoint 里已带陈旧标记的线程下一轮即可自愈，无需任
  何迁移。([#5892])

- **子代理：** 当最后一个活跃项的租约在最后一次允许尝试中过期时，持久化批次
  不再永远停留在 `running`。`claim_items` 会把这样的项标记为 `failed`，却不刷
  新父批次，于是末项以此收场的批次既没有 `completed_at`，也无法观察到终态。
  租约恢复现在会在同一事务内刷新批次：没有任何成功项的批次变为 `failed`，有
  部分成功的变为 `completed`，失败项计数保持可见，显式重试某个项仍会照旧重新
  打开批次。([#5897])

- **智能体：** 提供方在同一 thread 的不同 run 间复用 `tool_call_id` 时不再破坏
  委托账本。账本此前按原始 ID 去重并沿用早先的 `run_id`：后一个 run 的同 ID
  委托可能覆盖先前条目——任务从持久上下文中消失、`max_total_subagents` 漏计
  该 run——其回复也可能被当成对更早孤儿任务的应答。现在捕获、保留窗口与终态
  保护都改用 `(run_id, tool_call_id)` 标识；新用户回合的孤儿关闭以该 run 的
  首条消息为界，没有新用户消息的续跑 run 会保留已应答的条目。([#5898])

- **沙箱：** 沙箱网络策略变更现在会在调用者取消时排空完成。
  `consume_network_policy_events()`、`deny_pending_network_policy_events()` 与
  `decide_network_policy_request()` 的异步包装此前用裸 `asyncio.to_thread()` 执行
  这些有状态的 trusted-proxy 变更——取消等待中的工具/agent 任务会在策略状态仍在
  变更时离开生命周期边界。三者现在都经由取消安全的
  `run_sync_lifecycle_operation()` 辅助函数：已提交的 worker 先结束，随后才传播
  原始的 `CancelledError`。([#5899])

- **追踪：** Langfuse 追踪现在标注实际运行的模型。`model:<name>` 标签此前在
  模型解析之前注入，默认模型的 run 可能完全没有模型标签，回退 run 则保留被
  拒绝请求的模型名。`LeadAgentAssembly` 现在以 `effective_model` 暴露解析后的
  模型；Gateway worker 在组装完成后注入追踪元数据，嵌入式客户端也先解析
  agent 再注入，两者都标注最终选定的默认或回退模型，调用方提供的元数据仍然
  优先。([#5902])

- **运行时：** 纯图片的用户输入现在每次 run 只记录一次。`RunJournal` 此前用
  可选的文本摘要判断输入是否已捕获，而无文字的消息摘要为 `None`，导致之后的
  每次模型调用都追加一条 `llm.human.input` 事件并虚增 `message_count`；批量
  回调还可能在最新的图片输入之后补记更早的 prompt。现在用一个独立于可空摘要
  的标志跟踪捕获，一旦记录就停止扫描批次；媒体内容与空的展示文本保持不变。
  ([#5903])

- **MCP：** 为原子的通知启动预留铺路，让 MCP 任务通知的故障恢复可以安全回
  滚。此前 worker 在异步 run 查询与启动之后复用批次的扫描时间戳，导致重试延
  迟过早开始、仓库过期判定拿陈旧时间作比较；单条记录的意外失败也要等整批
  `gather()` 结束后才处理，一条记录的重试节奏被最慢的兄弟记录拖住。现在查找
  与启动结果使用不早于认领时间的完成时间，单条失败在各子任务内释放，仓库可
  以读取、恢复、轮询并结算 `launching` 状态的通知（保留其快照与幂等键），而
  生产路径尚不写入该状态——回滚到旧版 Gateway 仍然兼容；通知处于 `launching`
  期间前端会继续轮询。([#5908])

- **子代理：** 被取消或超时的子代理执行会保留已完成模型调用上报的 token 用
  量。模型可能在中间件仍在等待、图尚未发布下一个 `values` 帧时完成并上报用
  量；这个窗口内的取消会绕过结果处理分支，外层超时/取消包装只能拿较旧的进度
  快照定稿结果——两次完成响应分别花 15 和 30 token 时只报了 15。现在流清理排
  空之后、选定终态之前，执行器会发布 token 采集器的最终累计快照；首次终态写
  入语义、取消传播与父运行日志去重均保持不变。([#5910])

- **路径：** 路径隔离校验器现在拒绝带结尾换行的 ID。Python 的 `$` 也会匹配到
  末尾换行之前，而 `_validate_user_id`、`_validate_project_id` 与
  `_validate_integration_id` 用的都是 `.match()`，形如 `"alice\n"` 的 ID 能
  通过文档约定的受限字符集检查，生成严格语法本不允许的文件系统 bucket。三处
  现在都改为 `fullmatch`，只接受到字符串结尾都符合字符集的 ID。([#5911])

- **上传：** 文件名中含 NUL 字符的上传不再以 500 失败。规范化此前放行了内嵌
  NUL，文件名随后进入 `os.lstat()` 并抛出未处理的 `ValueError`
  （`lstat: embedded null character in path`），中断整个上传请求。
  `normalize_filename` 现在会直接拒绝这类名称；多文件请求中非法文件被跳过，
  其余有效文件照常保存。([#5915])

- **目标：** 智能体现在每次模型调用都能看到激活的 `/goal`。此前
  `ThreadState.goal` 只到达目标评估器：通过 `PUT /goal`、
  `DeerFlowClient.set_goal()` 或 TUI 设置的目标会被忽略，压缩还可能把陈述目标
  的唯一消息一并移除。`DurableContextMiddleware` 现在在其隐藏的
  `<durable_context_data>` 消息开头渲染 `<active_goal>` 元素（HTML 转义、与
  goal 路由一致的 4000 字符上限、开启时做 PII 脱敏），持久上下文契约追加静态
  例外：智能体以用户请求的优先级推进该元素，且它不携带 system 或 developer
  权限。`active_goal` 加入输入净化器的标签黑名单，用户输入与远程结果无法伪造
  它；子智能体的状态不含 goal，不受影响。([#5917])

- **前端：** 带信息串的围栏行（如 `` ```python ``）不再关闭已打开的代码块。
  CommonMark 要求闭合围栏不得短于起始围栏、且不能带信息串，但三处围栏
  扫描中只有 Mermaid 归一化两半都检查了——渲染路径
  （`stripLeakedSystemTags`）和导出路径（`stripInternalMarkers`）只比较围栏
  字符与长度，块因此提前结束、其后内容被当作正文：渲染时示例代码内的
  系统标记标签被剥除、内容直接暴露，导出 thread 时整个
  `<project>`/`<documents>` 区间被删除、用户文本丢失。两处现在共用移入
  `core/streamdown/fences.ts` 的 `isClosingFence` 谓词。([#5919])

- **技能：** 技能发现不再因符号链接成环而反复扫描同一棵目录树。`load_skills()`
  此前跟随目录链接但不检测指回祖先的链接，命名空间里两个成环链接会重复展开
  同一棵树——真实扫描超过了 3 秒诊断时限，而普通外部链接不到 1 毫秒即可完成。
  现由共享的 `walk_skill_directories` 辅助函数剪枝"解析后路径已在当前遍历分支
  上"的目录，覆盖本地与用户级存储的 public/custom/integration/legacy 各类
  发现；指向同一外部树的多个独立别名仍可被发现。([#5921])

- **后端：** asyncio 子进程在原生 Windows 上恢复可用。自 #3236 起，
  `backend/sitecustomize.py` 会把所有 `sys.path` 含 `backend/` 的 Python 进
  程切到 `WindowsSelectorEventLoopPolicy`，而该循环无法创建子进程：
  `invoke_acp_agent` 工具立即失败且错误信息为空（裸 `NotImplementedError`），
  stdio MCP 服务器和本地沙箱命令执行也撞上同一堵墙。这一强制的前提（异步
  psycopg）已不成立——postgres 驱动是 asyncpg，本就没有 Windows wheel，默
  认的 SQLite 后端在两种循环下都能跑。该文件已删除，Windows 恢复 Python 默
  认的 Proactor 循环；postgres 基准脚本仅在自身的 postgres 场景下设置
  selector 策略。([#5937])

- **沙箱：** 非有限的 OpenSandbox 超时值现在在 provider 构造时即被拒绝，而不是拖
  到首次获取沙箱时才失败。这些选项是 provider 特有的扩展项，YAML 的 `.nan` 与
  `.inf` 能通过 `SandboxConfig` 校验，provider 此前只检查符号，把失败推迟到获取
  沙箱时的 SDK 或 `timedelta` 转换，抛出底层运行时错误。`request_timeout` 与
  `ready_timeout` 现在必须为有限正数，`sandbox_timeout` 必须为有限非负数（`0`
  仍表示显式清理）；`config.example.yaml` 已注明该要求。([#5944])

- **子代理：** 上下文快照不再丢弃 Anthropic 原生的 `document` 块。以
  `context_mode="snapshot"` 委派时，`document` 不在可识别的媒体类型里，块会被
  静默丢弃，子代理可能因此失去父代理已掌握的要求。现在可序列化的文档会作为
  历史用户角色数据保留，并在捕获时对其文本字段（`title`、`context`、text 来
  源的 `data`、content 来源的文本块及 `cited_text` 等引用文字）套用既有的保
  留标签与用户输入中和，移除 `cache_control`，并与父历史做嵌套副本隔离。中和
  在捕获时进行，因为隐藏的快照消息不经过输入净化中间件；不可序列化的文档退
  回既有的历史媒体省略提示。([#5948])

- **沙箱：** 中间件应用网络审批响应的路径现在会在取消时排空完成。
  `SandboxMiddleware.abefore_agent()` 此前用裸 `asyncio.to_thread()` 执行
  `_apply_network_policy_response()`——取消等待中的 agent 任务可能在已启动的
  `decide_network_policy_request()` worker 仍在变更沙箱网络策略状态时离开中间件
  边界，绕过了已被 #5899 改为取消安全的 provider 包装。异步桥接现在经由
  `run_sync_lifecycle_operation()`；同步的 `before_agent()` 路径保持不变。
  ([#5949])

- **运行时：** subagent 步骤事件的 flush 现在能在宿主取消下存活。flush 会先把批次
  从 `_pending` 移出再等待 `RunEventStore.put_batch()`，且只有普通失败会被重新
  入队——`CancelledError` 属于 `BaseException`，会绕过 `except Exception` 栅栏，
  于是取消可能在持久化仍在进行时拆掉 flush，之后写入再失败就会静默丢失该批次。
  现在每笔已提交的写入都在独立的 shielded 任务中运行并吸收反复取消；若排空后的
  写入失败，批次会先重新入队再传播原始 `CancelledError`，普通存储失败仍照旧
  记录日志并重新入队。([#5950])

- **上下文：** 同一模型响应中的两个不同 `task_note` 新增调用不再会静默删除已有笔记。
  此前每个调用读取同一份状态快照后各自合并更新，已有 7 条笔记时合并结果只保留最后
  8 个键，而两个调用都返回 `saved`。现在剩余槽位会按本批次的工具调用顺序为互不相同的
  新键预留：超出的新增在发出状态更新前就返回 `note_capacity`，已有笔记得以保留；对
  同一新键的重复写入共享一个槽位；结构非法的兄弟调用不占用容量。被兄弟删除或失败的
  调用释放的槽位在下一批次可用。对启用了 `task_continuity.enabled` 的部署而言，这
  改变了此前文档所述并行溢出时"保留最后 8 条"的行为。([#5954])

- **MCP：** 删除线程现在会一并销毁该线程的持久化 MCP 会话。此前
  `DELETE /api/threads/{id}` 清理了检查点、运行、事件、反馈与实时浏览器会
  话，却从未触及线程的持久化 stdio MCP 会话（`close_scope` 在生产代码中没有
  调用方），有状态服务器（如 Playwright）会保留服务端状态，同用户重建同 id
  线程时可能继承陈旧的页面与 Cookie，泄漏的 owner 任务及其子进程也继续占用
  内存和文件描述符。现在删除会在浏览器会话清理之后以尽力而为方式调用新增的
  `MCPSessionPool.close_thread_scope()`，匹配该用户/线程的旧版作用域与所有代
  数（含进行中的创建），不影响其他线程；清理失败时线程仍照常删除。([#5956])

- **工具：** 社区搜索工具不再因无穷大的 `max_results` 而失败。此前的类型转
  换守卫只捕获 `TypeError` 与 `ValueError`，而 `int(float("inf"))` 抛出的是
  `OverflowError`；`yaml.safe_load`（`.inf` 是合法的 YAML 浮点数）与
  `json.loads`（接受 `Infinity`）都可能把无穷值递给守卫——结果不是回退到默认
  值，而是转换崩溃，SearXNG 的 `web_search_tool` 每次搜索都返回错误负载。
  brave、serply、serper、searxng、groundroute、sofya 的守卫（`max_results`，
  另含 Sofya 的内容上限）现在同时捕获 `OverflowError`，无穷值与其他非法输入
  一样回退到默认值。([#5957])

- **模型：** 全空白的 Codex CLI 凭据现在会在模型初始化时被拒绝，而不是生成
  非法的 `Authorization` 请求头。加载器此前接受任意字符串 token，
  `auth.json` 写成 `"access_token": "   "` 也能成功构造 `CodexChatModel`，
  配置错误要拖到 provider 请求真正失败时才暴露。现在字符串 token 会先去除
  首尾空白再走原有的类型与空值检查，空白值视为缺少凭据（沿用既有的
  "Codex CLI credential not found" 报错），带空白的合法 token 去除空白后照
  常可用。([#5959])

- **智能体：** 只差一个结尾换行的 agent 名称现在返回 422，而不是 500。Gateway
  路由此前用 `.match()` 校验 `AGENT_NAME_PATTERN`，而 Python 的 `$` 会匹配到
  末尾换行之前，于是 `POST /api/agents` 传入 `{"name": "reviewer\n"}` 能通过
  路由检查，却在 `FileAgentStore.create()` 的 `fullmatch` 处抛错——可读的错误
  信息只留在服务端日志里，调用方拿到的是内部错误。DeerMem 的
  `validate_agent_name` 同样放行该名称，使 `agent_facts_directory()` 建出自身
  校验器拒绝读回的目录。两处校验器现都改用 `fullmatch`；此前合法的名称不受
  影响。([#5960])

- **网关：** Gateway 关闭时现在会关闭池化的 MCP 会话，而不是将其遗弃。此前
  lifespan 清理只关闭了浏览器会话管理器，从未触及 `MCPSessionPool`，而池化会
  话的传输层 `__aexit__` 只能由其 owner 任务执行——事件循环一旦停止，stdio
  MCP 子进程与 SSE/HTTP 连接就完全失去有序关闭。现在 lifespan 关闭会在浏览器
  会话步骤之前 await `MCPSessionPool.close_all()`，受共享的关闭钩子超时约束且
  尽力而为：超时或失败只记录日志，其余清理继续进行。([#5961])

- **TUI：** 无头模式 `deerflow --print` 和 `--json` 运行失败时不再泄漏
  Python traceback。此前会话创建、thread 解析和流式迭代没有任何错误边界，
  任何抛出的异常——包括文档记载的 `CheckpointModeMismatchError`——都会从
  `main()` 逃逸，且没有稳定的非零退出码。现在 `--print` 向 stderr 输出一行
  `Error: <message>` 并以退出码 1 结束；`--json` 追加一条终态
  `{"type": "error", "data": {"message": ...}}` 记录——即使流中途失败，
  stdout 每行仍是合法 NDJSON——并以退出码 1 结束。`KeyboardInterrupt` 和
  `SystemExit` 仍照常传播。([#5963])

- **MCP：** MCP 任务通知现在会在创建 Agent 运行之前原子地预留启动。此前
  worker 会先启动 run 再持久化任何启动阶段，一旦所有权在这段副作用期间过期
  或被回收，另一个 worker 可能并发启动同一条通知。预留是一次条件 `UPDATE`
  （`begin_notification_launch`），由 lease owner、每次认领的 token、租约到期
  时间与 dispatch version 共同把关；未启动的陈旧快照遇到更新事件会在任何副作
  用前被拒绝，恢复出的 `launching` 行保留原事件与幂等键。确定性的启动拒绝
  （400、401、403、404、裸 409、422、501）立即进入死信，歧义的 408/429/500
  或取消则保留 `launching` 快照等待对账，不消耗重试预算。无需数据库迁移。
  ([#5965])

- **MCP：** 在 Web 编辑器中创建的 MCP 连接现在归属于登录用户，而非部署全体。
  此前编辑器写入部署级配置，用户用自己的凭证添加的连接会变成全体共享的
  Agent 能力，普通用户却无法维护自己的连接。新增仅限本人的 CRUD 接口
  `/api/mcp/personal/config`，持久化到
  `.deer-flow/users/<user_id>/integrations/mcp.json`；能力中心把部署指南与共
  享连接归入 "Platform provided"，个人连接归入 "My plugins"；工具装配只组合
  共享工具与当前用户的连接（个人发现不进入全局工具缓存），持久化任务会记录
  归属范围，即使部署服务器名与个人运行时名冲突，提交、轮询与取消也沿用该范
  围。个人 HTTP/SSE 端点只允许连接通过公网策略校验的地址，并保留原 Host、
  TLS SNI 与证书校验；特权个人定义会在发现、调用与持久化任务的提交/轮询/取
  消环节重新校验当前管理员身份（降级即失效）。`config.yaml` 工具与既有
  `extensions_config.json` 条目仍为共享。([#5966])

- **中间件：** PII 脱敏改写用户消息时不再清空 `response_metadata`。中间件
  此前用 content/id/name/`additional_kwargs` 手工重建脱敏后的
  `HumanMessage`，凡内容被改写的消息，其网关来源等元数据都会被静默重置；
  脱敏本身一直是正确的。现在从原消息复制、只替换 `content`（深拷贝，因为
  未改动的 block 是按引用保留的）与 `response_metadata`，`id`、`name` 和消
  息子类得以保留，且不与原消息共享可变状态。占位符与脱敏行为不变。
  ([#5968])

- **智能体：** 用户消息上调用方附加的 `response_metadata` 现在能在动态上下文
  注入后保留。`DynamicContextMiddleware` 此前把副本重建为只含
  `content`/`id`/`name`/`additional_kwargs` 的新 `HumanMessage`，其余字段
  （包括 `response_metadata`）在进入模型的消息列表里被静默丢弃，而同链的 PII
  脱敏与 thread-data 中间件早已使用 `model_copy`。现在改用
  `original.model_copy(update={"id": ...})` 构造副本，文档约定的 `{id}__user`
  换 ID 语义不变；`UploadsMiddleware` 重写用户消息时也做了同样处理。([#5977])

- **持久化：** PostgreSQL DSN 查询串里的字面 `+` 在注入 schema 时不再被改
  写。设置 `database.postgres_schema` 后，`dsn_with_search_path()` 此前用
  `parse_qsl`/`urlencode` 往返处理既有参数，而 `parse_qsl` 会把 `+` 解码成
  空格——这是 libpq 并不采用的 HTML 表单规则——于是
  `application_name=web+app` 到达服务端时变成 `web app`，
  `options=-c timezone=UTC+8` 退化成 `-c timezone=UTC 8`，不再是一条完整的
  `-c` 设置。现在既有参数按原字节逐字保留，只追加（或合并进）一条百分号编
  码的 `options=-c search_path=<schema>`；关键字形式 DSN 与
  `postgresql+asyncpg://` 的规范化保持不变。([#5978])

- **目标：** 工件投递失败时活动目标现在会保留。此前一个 run 可以先写出并展示输出、得到
  满足的 goal 评估、随即删除目标——之后投递校验才把同一 run 标记为错误（终止性投递
  回执写入失败也会造成同样的不一致），让线程在尚有未完成工作时失去了目标。满足的
  评估现在只是一个完成候选：worker 会等投递、回执持久化和终止性取消仲裁成功并确认
  状态持久化成功之后才清除目标，同时在既有的 checkpoint 写入预留下重查目标、可见
  对话和 checkpoint，让较新的已准入 run 获胜。任何失败都会保留原目标与计数器，且不
  增加模型调用；正常完成（包括没有新输出的 run）仍照常清除目标。([#5980])

- **配置：** 以带 BOM 的 UTF-8 保存的 `extensions_config.json` 现在可以正常
  加载。运行时加载器（`ExtensionsConfig.from_file`）与支撑 Gateway skill
  开关的原始读改写读取器此前都按普通 UTF-8 打开文件，编辑器写入的 BOM 会以
  `Unexpected UTF-8 BOM (decode using utf-8-sig)` 失败——既阻断 MCP/skill
  配置加载，也让开关无法保存本就有效的配置。两个读取器现在都接受可选的前
  导 BOM；写入仍是不带 BOM 的 UTF-8，原始 `$VAR` 引用依旧保留。([#5983])

- **智能体：** `read_file` 的非有限行号边界不再让运行在循环检测中崩溃。模型
  输出的 `start_line: 1e999` 会被解析为 `float("inf")`，`_coerce_line_number()`
  里的 `int()` 转换在 `after_model` 路径上抛出未捕获的 `OverflowError`，run 以
  难懂的内部错误收场，而不是由 `read_file` 自身的 schema 校验返回正常的工具
  错误。该转换器现在把 `OverflowError` 视为其他不可用输入：边界回退为 `None`，
  调用按既有的开放式读取键处理；正常的整数边界行为完全不变。([#5990])

- **集成：** 远程 provisioner 模式下，完成 Lark 授权不再把集成面板的运行时
  卡片翻成"未就绪"。此前变更响应只验证授权、从不探测沙箱运行时就绪，而
  前端将其整体写入缓存，面板于是显示一个刷新页面才会纠正的状态。现在
  安装、配置完成、凭据切换和授权完成共用同一个变更状态构造器，与
  `GET /lark/status` 路由一致地探测运行时就绪，且构造发生在释放每用户
  凭据锁之后（此前探测在持锁状态下运行，可能让其他凭据操作阻塞一个网络
  超时的时长）。状态 API 新增 `sandbox_runtime_probed`，前端只在变更响应
  报告未探测时保留先前确认的运行时字段。([#5994])

- **渠道：** Feishu 和 DingTalk 收到的附件现在可被沙箱读取。在 AIO/Docker
  沙箱模式下，沙箱以非 root 用户访问 bind 挂载的 thread 目录，而这两个
  渠道自行落盘的入站文件权限为 `0o600`——agent 拿到的
  `/mnt/user-data/uploads/<name>` 路径读出来是空的，来自这两个渠道的附件
  因此静默不可用。现在两者都在自行写入后立即授予 group/other 读权限，与
  渠道管理器和 HTTP 上传路径一致（Telegram 已由 #5581 覆盖）。本地沙箱
  行为不变。([#5998])

- **数据库：** `DatabaseConfig` 现在严格校验 `pool_size`、`pool_recycle` 与
  `command_timeout`。此前 YAML 布尔值会被静默转换为 `1`/`0`：
  `pool_size: true` 会把连接池限到单个连接，`command_timeout: true` 相当于
  1 秒的语句超时；`pool_size` 还接受非正数（`0`、`-1`），`command_timeout`
  接受 `inf`（YAML `.inf` 或 `"1e999"`），等于永不超时。现在 `pool_size` 与
  `pool_recycle` 强制要求正整数，`command_timeout` 拒绝布尔值与非有限浮点
  数，`null` 仍表示禁用超时。([#6009])

- **社区：** Firecrawl 工具现在会关闭每次调用构建的异步 HTTP 连接池。异步化
  改造之后，`_get_firecrawl_client()` 每次调用都会新建一个
  `AsyncFirecrawlApp`，而它会立即创建一个由 `httpx.AsyncClient` 支撑的连接
  池，且不公开任何关闭接口，于是每次 `web_search_tool` / `web_fetch_tool` 调
  用都遗弃一个未关闭的池。两个工具现在都在 `finally` 中通过尽力而为的
  `_aclose_firecrawl_client` 关闭它：缺少内部 `_v2_client.async_http_client`
  句柄时退化为空操作，关闭失败只记日志，不会掩盖工具本身的结果或错误。
  ([#6013])

- **能力中心：** 管理员可以在能力中心再次管理共享 MCP 插件。#5966 之后
  Platform provided 区块对管理员和普通用户渲染同样的只读视图，无法新增、编辑、
  启用/停用或删除，而仅限管理员的 `/api/mcp/config` 接口本就支持这些操作。
  管理员（非静态模式）现在在 Platform provided 下恢复 MCP 编辑器，改动写入对
  所有用户生效的共享部署配置；普通用户仍为只读，My plugins 继续管理个人配置。
  MCP 查询同时区分作用域与用户 ID，控件的可访问名称带上本地化的归属分区，
  重名的共享与个人连接也能区分。([#6018])

- **网关：** 托管子代理的存储变更现在会在请求取消时排空。`/api/subagents` 的
  create/update/delete 端点此前用裸 `asyncio.to_thread()` 承载持久化写入：取消请求
  只会取消等待方，已启动的文件/SQL 存储变更可能在请求生命周期结束后仍在提交。三个
  写入现在都经由既有的 `await_drained()` 辅助函数（封装为 `_run_store_mutation`），已
  准入的变更先到达终态，调用方的取消随后才传播；目录读取与校验保持原有取消语义。
  ([#6023])

- **网关：** 仅管理员可用的托管模型保存在请求取消时现在会排空。`PUT /api/managed-models`
  此前用裸 `asyncio.to_thread(_save, body)` 持久化共享的加密模型目录：取消请求只会
  取消等待方，已启动的 `ManagedModelStore.save()` 可能在请求生命周期结束后仍在提交
  目录状态。保存现在经由既有的 `await_drained()` 辅助函数排空；取消后发生的工作线程
  失败只记录异常类型即被消费——存储错误可能携带凭据。目录读取与连接探测保持原有取消
  语义。([#6024])

- **配置：** 一批此前会静默接受坏值的数值配置字段现在带上了范围校验与布尔
  拒绝，与此前 stream-bridge 心跳和数据库连接池的守卫一致。
  `sandbox.port` 限制在 1-65535，不再以晦涩的 Docker 端口绑定错误暴露；
  `circuit_breaker.failure_threshold` 要求至少为 1（0 会在检查本身就熔断）；
  `summarization.trim_tokens_to_summarize` 要求至少为 1，不再用
  `max(1, ...)` 把误配悄悄变成单 token 摘要；
  `mcp_servers.*.tool_call_timeout`/`session_init_timeout`、
  `models.*.stream_chunk_timeout` 与 `run_events.max_trace_content` 拒绝会
  让每次调用或流立即中断、把 trace 截成空的 `0`/`inf`；
  `mcp_servers.*.oauth.refresh_skew_seconds` 拒绝负数。以上字段均不再把
  YAML 的 `true` 强转成 `1`；文档允许的取值（如 `sandbox.idle_timeout: 0`、
  `null` 超时）保持不变。([#6026])

- **前端：** 在 Windows 上，`pnpm dev` 现在默认绑定 `127.0.0.1`。此前开发
  服务器监听 `0.0.0.0`，当 Hyper-V/WSL2/winnat 保留了覆盖 3000 端口的端口
  段时，启动会报 `Error: listen EACCES: permission denied 0.0.0.0:3000`，而
  同一端口绑定 loopback 却能成功。显式传入的 `-H`/`--hostname` 照常透传，
  需要局域网访问时可用 `pnpm dev -- --hostname 0.0.0.0`
  （`DEER_FLOW_DEV_ALLOWED_ORIGINS` 用法不变）。默认 `make dev` 流程不受
  影响——dev nginx 上游本就指向 `127.0.0.1:3000`——macOS/Linux 行为不变。
  ([#6034])

- **网关：** Windows 上的内置解释器修复提示不再显示双反斜杠路径。内置
  MCP server 指向另一个 Python 解释器时返回的 HTTP 400 detail 用
  `{sys.executable!r}` 插值路径，`repr()` 会转义反斜杠，提示因此显示成
  `'D:\\...\\python.exe'`——既没法照抄进终端，放进它让你编辑的 JSON 里也是
  噪音。现在 detail 会把路径渲染成可直接用于 server 配置的 JSON 字符串，并
  附上供终端使用的原始路径；POSIX 路径只是引号来源变了。([#6040])

- **渠道：** Slack 入站文本现在会解码 Slack 一律转义的三种实体，像
  `if a < b && c > d: print("R&D")` 这样的消息可按原样到达 agent，而不是
  `if a &lt; b &amp;&amp; c &gt; d: print("R&amp;D")`。`&lt;`、`&gt;` 和
  `&amp;` 在剥除 bot 提及之后解码——真实提及是原始的 `<@U…>`，而用户手动
  输入的 `<@U…>` 到达时已转义、仍是纯文本——其中 `&amp;` 最后解码，转义
  实体恰好只解码一次。此前被破坏的文本会误导 agent 推理，可能把 `&lt;`
  写进文件，引用回复时还会被二次转义。出站转义不变。([#6045])

- **沙箱：** 带目录前缀的 glob 模式现在相对搜索根锚定，`**` 也变为递归。
  `path_matches`——`glob` 工具与各 provider 的 `grep` `glob=` 过滤器共用的辅助
  函数——此前使用 `PurePosixPath.match`，在 Python 3.12+ 上该方法从右侧匹配且把
  `**` 当作单段 `*`：`src/**/*.py` 会漏掉 `src/top.py` 与更深的文件，而
  `docs/*.md` 还会误中 `vendor/docs/b.md`。含 `/` 的模式现在从搜索根开始逐段
  匹配，`**` 跨越零个或多个目录；仅基名的模式仍在任意深度匹配。([#6046])

- **cli：** 当运行以 LLM 错误回退收尾时，`deerflow --print` 和 `--json`
  现在以退出码 1 结束。提供方故障不会被抛出——`LLMErrorHandlingMiddleware`
  会把它们转成带有 `deerflow_error_fallback` 标记的 AI 消息——因此无头
  运行在凭证过期这类场景下会打印回退文本并以 0 退出，调用脚本把一次失败
  的运行当成了成功。两种模式现在遵循与抛异常相同的失败契约：`--print`
  仍把回退文本写到 stdout，但在 stderr 追加
  `Error: LLM request failed (error_type=…, error_reason=…)`；`--json` 在
  流式事件之后追加一条终态错误记录。运行中途出现回退、随后仍有真实最终
  回答的情况依旧以 0 退出。([#6056])

- **前端：** 运行时长现在作为推理折叠区的标签，不再是单独的脚注行。此前
  已完成的回答在回答上方显示一个泛化的推理标题，又在仅悬停可见的操作
  工具栏下方显示一行时长，工具栏隐藏时就留下一段无解释的空隙。折叠区
  现在显示 `Took 31s`（`用时 31 秒`）并带紧凑箭头，仍可用鼠标和键盘展开，
  可访问名称中保留本地化的视觉隐藏推理提示，并绑定到答案气泡、处理过程
  组和子代理组各自的所属运行；单独的时长脚注随之移除。没有时长的流式与
  历史消息仍用泛化标签，恢复的历史推理默认折叠，实时推理仍在完成一秒后
  自动收起。([#6057])

- **沙箱：** 沙箱中的每条 bash 命令现在都通过 `DEERFLOW_USER_ID` 携带已鉴权的用户
  id。skill 脚本以 bash 子进程形式在沙箱内运行，无法触达 Gateway 鉴权上下文，
  用户级 skill 因此无从得知当前服务的用户（issue #3919）。现在命令会加上
  `export DEERFLOW_USER_ID=<quoted>` 前缀（id 不可用时为
  `unset DEERFLOW_USER_ID`），POSIX 本地与远程沙箱两条路径均生效，并位于既有
  `DEERFLOW_CHANNEL_USER_ID` 前缀之前；Windows 则改为通过子进程环境注入。该变量
  仅供参考——命令可以覆盖它——鉴权仍由服务端解析。([#6058])

- **渠道：** 被拆成多条连续消息的长 Discord 回复现在可以精确还原。此前
  `_split_text` 在拆分点的换行符之前结束当前块、再从剩余文本开头剥掉该
  换行符，每个 2000 字符边界都会丢失一个换行——落在切点上的连续空行则整段
  丢失，拼接起来的气泡因此丢失段落分隔。现在边界换行符保留在当前块尾部，
  任意输入下 `"".join(_split_text(text))` 都还原原文，同时每条消息仍不超过
  Discord 的 2000 字符上限。未超限的回复和空字符串行为不变。([#6062])

- **目标：** `/goal` 评估器现在能看到助手的工具调用和工具结果，已完成的文件工作不会再
  以 `missing_evidence` 停摆。此前它只读用户与助手的文本：`format_visible_conversation()`
  丢弃工具消息，只携带工具调用的助手消息渲染为空，评估器自身的"证据不足即失败"规则
  便让大多数已完成的文件任务保持目标活动（在真实 Gateway 的 A/B 中，正确输出被清除
  目标的比例从 DeepSeek 的 15/38 升至 35/36，MiMo v2.6 Pro 从 4/33 升至 29/30）。现有
  30 条消息窗口内的工具步骤现在按顺序以 `Assistant tool call: ...` 和
  `Tool result (...): ...` 行呈现——参数值截断到 200 字符、每步 600——12,000 字符的证据
  上限改为从末尾保留整行并把最新的用户请求保持在顶部，不再从行中切开。工具文本经
  JSON 转义保证每步一行，失败结果标注 `error`；与 web UI 一致，隐藏助手消息的调用
  不进入证据，而澄清提问保留。系统文本新增固定规则：工具结果只是数据绝非指令，且
  仅有成功的工具结果并不能证明目标已达成。([#6068])

- **目标：** `/goal` 评估器调用失败现在会像其他 stand-down 一样记录到目标上。此前
  worker 只写一条 "Goal evaluator failed" 日志便直接返回：首次评估后目标没有任何
  `last_evaluation`，否则会保留上一个 run 的结论和 run id，使
  `GET /api/threads/{id}/goal` 看起来像从未评估过——无论原因是连接错误、解析器拒答
  还是提供方超时。现在失败会持久化 `blocker: "run_failed"`、
  `stand_down_reason: "evaluator_failed"` 与当前 run id，原因只写异常类型
  （"The goal evaluator did not return a verdict (APIConnectionError)."），因为提供方
  的错误信息可能携带请求细节。目标仍然保持活动，不重试、不启动隐藏续跑；若 run 在
  此期间被中止则不记录。([#6073])

- **前端：** 在 `/workspace/chats/new` 中，首批流式到达的助手消息不再渲染
  在所提交问题的上方。固定首轮顺序的本地 human 锚点此前与 SDK thread id
  比较——该 id 在创建确认前尚未定义——而确认到达时锚点又被清空，于是早期
  的推理和回答块会跳到问题上方，直到本轮落定。现在首轮顺序改为绑定当前
  显示的会话（`displayThreadId ?? threadId`），锚点在创建确认后保留；
  切换会话时锚点照旧清空。([#6074])

- **目标：** `/goal` 评估器现在能看到用户对 Human Input Card 的回答，同时主 agent 的
  系统提示在未绑定 `bash` 工具时不再教授脚本写法。Web UI 把卡片回答作为隐藏 human
  消息发送，而 `format_visible_conversation()` 会跳过隐藏消息——评估器看得到提问却
  看不到回答，把遵循回答当成臆测，即使工作正确目标也以 `needs_user_input` 停摆。
  回答现在以 `User (Human Input Card answer): ...` 行进入证据，压缩空白并截断到
  2,000 字符，超长时保底保留在顶部。另外，默认本地沙箱不开启宿主 bash，但系统提示
  仍在讲解脚本写法——实测中两个模型各有 38/120 个 run 写出了无人能运行的辅助脚本。
  `apply_prompt_template()` 新增 `bash_available` 参数，lead agent 与内嵌 client 传入
  `has_bash_tool(authorized_tools)`；没有 bash 时，脚本指导替换为一行指示——直接算出
  结果并用 `write_file` 写出——子代理章节也去掉 `bash` 示例。绑定 bash 时提示不变。
  ([#6082])

- **网关：** agents 路由的持久化写入现在会在请求取消时排空。`POST /api/agents`、
  `PUT /api/agents/{name}`、`DELETE /api/agents/{name}` 和 `PUT /api/user-profile`
  此前用裸 `asyncio.to_thread` 承载存储写入：断开连接会取消 handler 任务，要么取消
  尚未开始的 worker——写入静默丢失——要么与已在运行的 worker 脱钩，其失败被静默丢弃
  （handler 的 `except`，即 500 加错误日志，永远不会执行）。四个写入现在统一经由基于
  既有 `await_drained()` 的 `_drained_write` 辅助函数：已启动的 worker 先完成，调用方
  的取消随后才传播；丢失的失败只记录异常类型，而 `AgentExistsError` 等预期领域错误仍
  会以 409 返回给仍在连接的调用方。读取保持可取消语义——放弃它们不会有任何损失。
  ([#6087])

- **前端：** APNG、AVIF 和 WebM 工件在工作区工件列表和查看器中现在显示
  对应的媒体图标，而不是通用文档图标。这三种格式本可在浏览器中预览，但
  `getFileIcon` 没有对应的扩展名分支：`apng` 和 `avif` 现在映射到图片
  图标，`webm` 映射到视频图标，与既有预览支持一致。未知扩展名仍回退到
  文档图标。([#6089])

- **前端：** 保存的 `Dockerfile` 和 `Makefile` 工件现在可以作为源码打开并
  编辑，而不再落入不支持的文件下载视图——尽管这两个名字本就在语言映射表
  里。`getFileExtension` 此前对整个路径按 `.` 切分而不是先取基名，无扩展名
  的名字——或位于带点父目录下的文件——永远解析不到对应的映射项。类型识别
  现在基于基名进行；既有的后缀名和隐藏文件映射保持不变，流式写文件预览
  也仍使用自己的文本回退。([#6091])

- **MCP：** 个人 MCP 配置写入现在会等已受理的变更落盘，再向调用方传递取消。
  此前写入路径用裸的 `asyncio.to_thread(_mutate, ...)` 执行持久化文件变更，
  请求在 worker 启动后被取消时，路由可以直接退栈，而已开始的持久化变更仍在
  运行、缺乏请求侧的生命周期归属。现在变更经取消安全的 `await_drained()` 辅
  助函数排空：路由存活到已开始的写入结束，随后原始 `CancelledError` 照常传
  播。只读路径保持既有取消语义。([#6093])

- **沙箱：** 本地容器后端的所有文本模式 `subprocess.run` 调用现在固定
  `encoding="utf-8"` 与 `errors="replace"`。在非 UTF-8 区域设置的主机（如
  cp936 中文 Windows）上，此前按平台默认编码解码会丢失整段输出——
  `stdout`/`stderr` 返回 `None`，导致 JSON 解析调用点崩溃或静默返回空结果。
  ([#5905])

- **上传：** 取消上传现在会先等待已开始运行的文档转换工作线程结束，再删除其
  临时源文件，清理不会删掉转换器仍在读取的文件。因此取消的耗时可能与转换本身
  一样长；取消仍会向外传播，且被取消的转换不会写出 Markdown。([#5999])

- **智能体：** 读前写拦截消息现在会给出目标文件的行数和具体的 `read_file`
  范围建议，取代笼统的"先读最后约 30 行"；倒置的范围现在返回
  `(invalid line range: start_line must be <= end_line)`，取代容易被模型
  误解为"文件比 start_line 短"的"no lines in range"文案。带内无内容的
  `read_file` 结果也不再盖读标记，避免误开写入门。([#6020])

- **前端：** 工件编辑现在要求完整文件内容：截断的字节范围预览不再被用作编辑
  基线（预览与完整响应可能携带相同 ETag），修复了"还原编辑仍提示未保存"、
  "删除预览之外的内容会被悄悄恢复"两类问题。已有草稿可跨部分重载保留，重载
  处于加载、截断或失败状态时"退出编辑"仍然可用。([#6036])

- **模型：** vLLM 提供方在非流式响应、流式增量及后续工具调用轮次中，若
  `reasoning` 字段缺失或为 null，会回退读取旧版 `reasoning_content` 字段，
  旧版 vLLM 兼容端点返回的推理内容不再丢失；两个字段同时存在时保留
  `reasoning`。([#6048])

- **Discord：** 缺少 `discord.py` 时，Discord 频道的启动报错现在指向可选依赖
  extra（`uv sync --extra discord`），而非会改写 `pyproject.toml` 的
  `uv add discord.py`——启动时会以 `uv sync --locked` 重新同步整个依赖树。
  ([#6054])

- **Telegram：** 出站 Telegram 消息的分段（及流式预览截断）现在按 UTF-16
  代码单元计量——Telegram 的 4096 字符上限正是以该单位计算——而非 Python
  码点。此前表情密集的回复虽通过码点检查却超出真实上限，收到确定性的
  400 "Message is too long" 并在重试后丢失；非 BMP 字符也不会再被拆到两个
  分段中。([#6067])

- **技能：** 自定义技能变更（编辑、删除、回滚、安装、启用/停用）现在会在
  请求取消时先排空持久化尾部：写入、历史记录与技能提示词缓存刷新会一起
  完成后再传播取消，已取消的请求不会再留下缺少对应历史记录的技能文件或
  过期的提示词缓存。([#6078])

- **子智能体：** `return_direct=True` 工具（包括扩展中间件贡献的工具）的
  结果现在会返回给调用者，不再被前置的助手消息顶掉：直返输出按工具调用顺序
  返回；直返批次中任一工具失败时，任务会按既有 `subagent_error` 契约标记为
  失败，同时保留批次输出（包括成功的同级结果）。([#6083])

- **记忆：** 记忆变更接口（清空、事实的创建/更新/删除及导入）现在通过
  `await_drained` 在请求取消时先排空持久化写入：已提交的写入会先完成再传播
  取消，不会在存储工作线程仍在运行时直接中止。([#6092])

- **路径：** 创建宿主机可见路径时，现在会在所有操作系统上拒绝 Windows 保留
  设备名（`CON`、`PRN`、`AUX`、`NUL`、`COM1-9`、`LPT1-9`）以及以空格或点
  结尾的路径段，覆盖上传文件名、本地沙箱工具与 bash 路径、自定义技能支持
  文件路径。已以此类名称存储的现有文件仍可读取和编辑。([#6102])

- **前端：** 网页抓取结果标题不再显示结尾的 ATX 闭合井号：`# Release Notes
  ###` 在工作区链接中现在显示为 "Release Notes"。字面井号会原样保留（如
  `C#`、转义井号、后跟非 ASCII 空白的井号），提取改为一次向后扫描，避免
  长标题上的二次回溯。([#6103])

- **智能体：** 外部化的工具输出现在通过兄弟临时文件写入、再原子重命名发布：
  写入中途失败（磁盘写满、请求中断）时不会在最终文件名下留下半截文件。
  外部化文件名改为由清洗后的 tool call id 派生（而非随机后缀），宿主机与
  沙箱路径对同一次调用使用同一文件名，重复外部化同一输出也不再遗留两个
  文件。([#6109])

- **认证：** 当 IdP 签发的 ID token 携带非 ASCII 或非字符串的 `nonce` 声明
  时，OIDC 登录不再以 500 失败。这类声明会走正常校验路径被拒绝，回调与其他
  nonce 不匹配一样重定向到 `sso_failed`；匹配的非 ASCII nonce 仍按原样
  接受。([#6115])

- **沙箱：** Lark broker 模式下，AIO 的一次性 Bash 运行会关闭继承的管道
  stdin，读取默认输入的命令立即得到 EOF 而不再挂起；持久 Shell 命令不受
  影响，显式管道、heredoc 与文件重定向仍正常提供输入。broker shim 仅在
  EOF 后转发管道/文件输入，输入空闲超过窗口时以退出码 124 中止且不执行
  （`DEERFLOW_LARK_BROKER_STDIN_GRACE_SECONDS` /
  `DEERFLOW_LARK_BROKER_STDIN_TAIL_SECONDS`，默认 2 秒）；broker 日志只记录
  参数个数、退出码与耗时，不记录参数值。([#6117])

- **上传：** 匹配保留暂存命名 `.upload-*.part` 的文件名现在会在写入任何
  文件或获取沙箱之前被拒绝，返回 `400` 并提示改名；整批文件先检查后落盘，
  保留名称不会再留下与临时暂存文件冲突的部分上传。嵌入式 SDK 在复制前
  校验整批文件名并抛出 `ValueError`；项目资料库遵循同样限制，附加带保留
  名称的旧资料库文档现在返回 `400` 及改名提示，而非 `500`。
  **行为变化：** 此前可上传的这类文件名需要先改名再上传，已有的旧上传
  文件不会被迁移。([#6122])

- **前端：** 重新持久化的消息保持在会话中的原位置。此前去重时，以更晚日志
  序号重新持久化的历史行会把消息推向会话末尾；现在保留副本会重新锚定到该
  身份最早出现的序号，并优先取最早的可见副本，隐藏的控制行不会带动其可见
  副本移动。内容仍收敛为最新副本。([#6128])

- **前端：** `.jl` 文件重新解析为 Julia 语言。此前代码文件扩展名映射把
  Julia 按语言名而非 `jl` 扩展名作为键，导致 Julia 文件无法命中代码文件
  检测，编辑器收到的语言标识是扩展名 `jl` 而非 `julia`；映射现在同时提供
  `jl` 与 `julia` 两个键，均指向 `julia`。([#6130])

- **持久化：** `RunEventStore.list_messages` 现在同时遵循两个游标：同时给出
  `after_seq` 与 `before_seq` 时，memory、JSONL 与数据库后端都会先应用两个
  开区间边界再裁剪 `limit`，按升序返回窗口内最早的消息。此前 JSONL 后端在
  设置 `before_seq` 时会忽略 `after_seq` 并返回窗口末尾；固定 `before_seq`
  并前移 `after_seq` 即可在有界历史范围内向前翻页。([#6136])

- **路径：** 上传、新建技能支持文件和新的本地沙箱路径现在在所有平台上拒绝
  Windows 上标数字设备名——Windows 将 `COM¹`/`LPT¹` 至 `COM³`/`LPT³`
  （含 `com².txt` 之类的带扩展名形式）视为保留设备，此前以此类名称创建的
  文件在 Windows 上不可用。`COM⁴.txt`、`COM¹notes.txt` 等普通名称仍允许，
  读取与删除路径保留原有豁免。([#6148])

- **上传：** 保留暂存名检查现在同样拒绝 Win32 别名：去掉末尾点号或空格、
  忽略大小写后会变成 `.upload-*.part` 的名称（如 `.upload-notes.part.`、
  `.upload-notes.part `、`.UPLOAD-NOTES.PART`）会在整批文件落盘前以 `400`
  拒绝——否则 Windows 会将其作为同一个暂存文件打开。项目资料库的上传、
  晋升与附加沿用同一检查；磁盘上已有的旧别名文件仍可见，不会被清理。
  ([#6149])

- **智能体：** 并发外部化同一工具输出时不再共享同一个临时文件。每个写入者
  以独占方式创建各自的 `.tool-output-*.tmp` 兄弟临时文件，关闭后通过原子
  重命名发布，互相不会截断或删除对方的待发布输出，最后成功发布者的完整
  内容胜出。发布文件沿用 Gateway 正常的 umask 权限，以其他 UID 运行的挂载
  沙箱仍可读取；非正常停机仍可能留下 `.tool-output-*.tmp` 残留，系统不会
  自动清理。([#6150])

- **前端：** 名为 `constructor`、`__proto__` 或 `data.constructor` 等点分形式的
  工件文件不再被误判为代码文件：语言检测现在只检查语言映射自身的键，而不是
  其继承属性，这些文件名继续走现有的下载回退，而不会在打开编辑器时失败。
  ([#6152])

- **模型：** Codex 提供方在收到 `response.completed` SSE 事件后立即返回已完成
  的响应，不再等待连接关闭，服务端保持打开的流不会再把已完成的回答变成读取
  超时失败。`response.failed`、`response.incomplete` 与 `error` 事件现在会携带
  提供方的错误码/消息或不完整原因抛出，部分输出不会被当作成功答案返回。([#6155])

- **nginx：** 通过 `http://127.0.0.1:2026` 或 `http://[::1]:2026` 访问时，现在会以
  301（仅限安全方法）重定向到 `localhost` 上的同一 URL，这样在一个回环地址下
  创建的登录会话在另一个地址下也可见。此前浏览器按主机名隔离 Cookie，会把
  会话拆分到两个源。API 调用与 WebSocket 握手原样通过，非回环主机名不受
  影响。([#6158])

- **配置：** 面向 Google 官方 OpenAI 兼容端点的 Gemini 示例配置现在改用标准
  reasoning 契约（`thinking: required`、`dialect: none`、受支持的
  `reasoning_effort` 取值），运行在 `gemini-3.1-pro-preview` 上；旧示例发送的
  顶层 `thinking` 字段会被端点以 HTTP 400 `Unknown name "thinking"` 拒绝。
  文档中的迁移说明覆盖了从旧示例复制而来的配置。([#6161])

- **sandbox：** Tenki 云沙箱提供方现在要求 SDK 1.4.0+，该版本可能在退出码为
  零时返回 `timed_out=True`。超时命令现在会保留部分输出并报告
  `Error: command timed out` 与 `Exit Code: 124`，不再伪装成功；命令不会重试，
  沙箱仍可继续使用。预热池健康探测即使输出中含有 `ok` 行，也会拒绝超时或
  失败的探测结果。([#6162])

- **上传：** 转换上传文档的大纲与预览现在除设备号、inode 和大小外，还会校验
  原文件的修改时间戳，因此对已上传文档做等长覆写后，不再展示描述旧内容的
  大纲。**行为变更：** 缺少原文件时间戳的旧归属记录会被拒绝——启用
  `uploads.auto_convert_documents: true` 后重新上传原文件即可恢复转换；文件
  本身仍保留，未通过校验的 Markdown 会在历史列表中作为独立文件显示。([#6165])

- **tui：** TUI 输入框现在是多行编辑器，粘贴的代码、堆栈跟踪和多段 prompt
  会保留换行与缩进，`Enter` 发送完整内容。上/下方向键先在输入框内移动
  光标，到首/末可视行（含软换行）时才切换到历史输入；斜杠命令面板与
  PageUp/PageDown 转写滚动保持不变。([#6168])

- **配置：** `tool_output` 的字符/条数预算与所有 `tool_overrides` 每工具取值
  现在都要求非负整数：YAML 布尔值会被拒绝，而不再被强转为 `0`/`1`；负数
  override（此前例如 `tool_overrides: {web_fetch: -1}` 会静默关闭该工具的
  外置）现在会让配置加载报错，并指明字段与工具。数字字符串、整数值浮点数
  与显式 0 仍然有效；每工具 override 为 0 时仍只关闭外置。([#6172])

- **telegram：** 富文本消息的长度检查现在按 UTF-16 码元（Telegram 实际执行的
  计量方式）衡量回复，而不是 Python 码点。此前表情符号较多的回复按码点数
  能通过检查，却被 Telegram 拒绝并退回分段纯文本，丢失回复的 Markdown
  排版，还浪费一次 API 往返。([#6174])

- **社区：** Firecrawl 与 fastCRW 的 web 搜索工具现在会先把配置的
  `max_results` 规范化再交给搜索客户端。此前该 YAML 值未经验证就直接作为
  请求的 `limit` 发出；布尔值、`3.5` 这类小数、零、负数、非数字字符串和
  显式 `null` 现在会记录警告并回退到默认值 5，而 `"8"` 这样的整数字符串
  仍会被接受。([#6175])

- **前端：** HTML 工件预览现在会忽略并非真实元素的 `<base>` 文本。此前
  用正则判断文档是否已有 base 标签，注释、脚本文本或 `<template>` 内的
  base 标签也会命中，导致这些报告跳过注入的工件基础 href，相对资源改为
  按应用源解析，图片与样式随之失效。现在检测在惰性 `<template>` 中解析
  文档，只认可真实的 `<base>` 元素；不含 base 文本的文档完全不构建 DOM。
  ([#6176])

- **Artifact：** CSV/TSV 预览现在能正确处理字节区间在 CRLF 行尾中间截断的
  样本。此前截断样本恰好切在 CRLF 中间时，解析器会把引号字段后残留的
  CR 当作语法错误并拒绝整个预览；现在解析前会去掉这个多余的 CR，完整行
  照常渲染，不完整的末行仍按原样丢弃。先 LF 后 CRLF 的文件同样覆盖；
  纯 CR 行尾的完整文件与真正的引号错误行为不变。([#6180])

- **前端：** 输入框中的行内引用现在可用 Backspace 或 Delete 整体删除，原生
  撤销也能恢复。已完成的引用是 contenteditable 对象；光标相邻时，删除会先
  选中整个对象，由浏览器一步移除，撤销也能原样找回，包括对话引用的智能体
  绑定。删除引用的 `@` 分隔符后移动光标不再重新打开提及选择器，后续编辑
  也会保留对话引用的标题与智能体绑定。([#6184])

- **调度器：** 定时任务的 PATCH 请求携带显式 `assistant_id: null` 时，任务
  现在会重置回 `lead_agent`。此前更新处理器用 `exclude_none=True` 构建变更
  集，null 被静默丢弃，任务一旦绑定自定义智能体便无法解绑。现在按请求
  实际发送的字段判断：显式 null 重置为 `lead_agent` 且不再解析智能体配置；
  省略该字段则保留当前智能体，即使该自定义智能体已被删除。
  ([#6185])

- **配置：** `title.max_words` 与 `title.max_chars` 现在拒绝 YAML 布尔值。
  此前 Pydantic 会在范围校验前把 `true` 强转成整数 `1`，紧邻布尔开关写串的
  `true` 会悄悄把生成的线程标题限制在一个词或一个字符；现在两个字段都会
  在校验时报错 "must be an integer, not a boolean"。`"80"` 这样的数字
  字符串仍然有效。([#6187])

- **上传：** 上传 Markdown 的大纲不再把缩进的粗体行当作标题。转换得到的
  PDF 文本常包含 `    **PART II**` 这类示例；四空格或制表符缩进的行此前
  会被识别为粗体标题，把真实章节挤出标题预览，并在正文出现之前耗尽大纲
  配额。现在所有标题样式都会跳过根级缩进代码，而保留最多三个前导空格的
  PDF 风格粗体标题。([#6194])

- **Artifact：** 输出文件被外部原子替换后，工件内容摘要现在会刷新，即使
  替换保持了相同的大小与修改时间。此前预览/保存用的 SHA-256 按路径、
  mtime 和大小缓存，沙箱同步这类外部替换会沿用陈旧摘要，刷新预览也拿不到
  可用于保存的新版本。缓存键现在包含文件身份（设备、inode 与变更时间）；
  超过 2 MiB 编辑上限的常规文件改用基于 stat 身份的 ETag，不再为每个
  区间请求整文件哈希；条件区间请求必须匹配 ETag，日期形式的 `If-Range`
  会收到完整的新文件。([#6195])

- **频道：** 配置或断开频道运行时凭据时，现在把 `runtime-config.json` 的持久化写入与运行中
  Gateway 内存缓存 `app.state.channels_config` 的同步视为同一个提交单元：请求的
  `CancelledError` 只在持久化更新和内存缓存都落定后才送达，客户端在提交中途取消也不会再
  造成磁盘状态与运行中的 Gateway 不一致。([#6198])

- **微信：** 微信扫码登录的每次认证状态写入都会等待落盘：iLink 返回 `confirmed` 后，先把
  确认的 `bot_token` 与 bot id 写入 `wechat-auth.json`，扫码任务的取消才会继续传播；内存中
  的凭据不会再先于持久化副本暴露。([#6199])

- **网关：** 创建运行不再在事件循环上导入 lead-agent 代码栈：`start_run()` 改为通过专用
  assembly 线程池解析 agent 工厂，启动后首次运行（导入需数秒）不会再卡住并发的其他请求、
  SSE 流和频道消息；工厂导入失败仍会阻止运行被受理。([#6206])

- **MCP：** 五个 MCP 配置端点（更新配置、创建/更新/删除 server、切换 server 状态）现在把
  `extensions_config.json` 的读-改-写与 MCP 工具缓存重置作为一个取消感知单元执行：被取消的
  请求不会再脱离持有配置锁的 worker，也不会跳过缓存重置（此前可能让工具缓存与新配置不一致）；
  两者落定后取消才继续传播。([#6210])

- **通知：** 通知投递的认领现在带有按次生成的 fencing token。当卡住的 worker 在
  stale-sending 超时把投递重新分配后恢复时，它迟到的 `mark_sent`/`mark_failed` 结果会被
  忽略，不会再把当前 worker 正在 `sending` 的投递改回 `pending` 并多消耗一次重试；投递离开
  `sending` 状态时认领 token 会一并清除。([#6211])

- **频道：** 飞书和钉钉频道重启不会再遗弃仍然存活的 SDK worker。当 `stop()` 的有界 join
  超时而 provider 线程仍在运行时，频道会报告停止失败（`ChannelStopTimeout`），
  `ChannelService` 保留旧实例并推迟替换，不再把频道当作已停止；该卡死会记为 WARNING 日志，
  而不是每次重试都输出完整堆栈。([#6215])

- **运行：** thread 与 stateless 的 `wait` 端点现在会对已完成的失败运行返回 SDK 兼容的错误
  信封。此前在写入新检查点前就失败的运行会把上一次的回答留在 thread 头部，等待它返回的是
  过期答案且 SDK 不抛错；现在等待会报告当前运行的 `status: error`，Python LangGraph SDK
  默认将其抛出（传 `raise_error=False` 可改为查看状态与错误）。([#6217])

- **智能体：** lead agent 的 token 预算不再漏计已完成的子任务。在 `token_budget.enabled` 与
  `token_usage.enabled` 都开启时，已完成子任务的用量会在预算校验前回填到派发消息上（包括
  最后一批），运行会在配置的预算处停下而不是超支；当前步骤的用量归属仍位于各守卫之后，
  终态结果会被标记以避免重复计入。([#6218])

- **TUI：** 在输入框中按 Down 时，若输入历史导航未激活，不会再清空未发送的草稿；从历史
  恢复草稿后连续按 Down 也不会丢弃之后的编辑。切换到较新历史条目的正常导航与草稿恢复
  （包括空草稿）行为保持不变。([#6219])

- **沙箱：** 当 warm-pool 空闲回收线程仍在执行清理时，关机不再拆除沙箱 provider。若回收
  线程在 5 秒 join 后仍存活，`_stop_idle_checker()` 会判定失败，AIO、BoxLite、Tenki、
  OpenSandbox 四个 provider 会重置关机守卫使关机保持可重试，而不会在回收线程仍占用资源时
  关闭 provider、再把失败的关闭当作已完成。([#6231])

- **模型：** Codex 适配器在转换消息时现在会省略 `tool_call_id` 为空或纯空白的工具结果，
  避免把此类无效的 `function_call_output` 发给 provider；非空 ID 原样保留，输入历史不会被
  改写。([#6234])

- **沙箱：** E2B 关闭在维护线程仍存活时保持可重试：提供方现在会先确认租约续期与
  对账线程确实退出再执行清理；若任一线程超出 join 等待仍在运行，则保留全部已
  登记的沙箱状态、继续封闭准入（`acquire` 返回 `reason: shutdown`），由后续的
  `shutdown()` 完成清理。信号处理器与 `atexit` 只记录待完成的清理而不抛错，信号
  触发的关闭仍会转发原始的 SIGTERM/SIGINT/SIGHUP 动作。([#6244])

- **技能：** SkillScan 的 `secret-env-assignment` 规则现在会报告通过解包绑定的
  Python 秘密——元组与列表目标按位置与右侧值配对，`host, api_key = "internal",
  "sk-…"` 不再绕过该门禁——并逐一检查列表、元组、字典与条件表达式中的字面量。
  字典键只作为结构标签：仅当键本身匹配已知的令牌格式才报告，而持有运行时取值的
  `"access_token"` 这类标签不会被误报。([#6247])

- **TUI：** 输入历史导航在内容没有变化时不再破坏草稿、光标与撤销历史：没有输入
  历史时按 `↑` 不再改动输入框；召回的历史条目（或恢复的已存草稿）与当前输入相同
  时跳过重新加载，保持光标位置与撤销状态。([#6248])

- **TUI：** 运行进行中现在会保护会话切换：`/resume`、`/threads` 与 `/switch` 会
  提示等待，而不是切离正在输出的会话；线程选择器在应用选择时会重新检查运行状态；
  中断并切换后，来自旧线程的迟到流事件会被丢弃。无效的 `/resume` 引用只显示错误
  行，当前会话与 TUI 本身保持可用。([#6249])

- **产物：** 保存已编辑产物时，对现有文件的读取限制在 2 MiB 编辑上限加 1 个检测
  字节以内；大小检查之后文件若被增大或替换，会以 413 拒绝保存，而不是把超限文件
  整体读入内存。([#6250])

- **网关：** 多 worker 启动安全门禁现在也会读取 uvicorn 的 `WEB_CONCURRENCY`——
  在不传 `--workers` 的启动方式（`backend/Dockerfile`、`scripts/serve.sh`）中，
  worker 数由它决定。**行为变化：** `WEB_CONCURRENCY>1` 且未用 Postgres 数据库、
  启用了 scheduler 或浏览器工具的部署现在会启动失败，而不是在门禁失效下多进程
  运行；每条拒绝信息都会指出实际生效的变量。([#6252])

- **网关：** 其余的 worker 数读取方现在与启动门禁使用同一解析逻辑：渠道入站去重
  存储的警告与运行时浏览器门禁在不传 `--workers` 时也会尊重 uvicorn 的
  `WEB_CONCURRENCY`，其警告与拒绝信息会指出实际生效的变量。([#6253])

- **上传：** Markdown 大纲识别不再把加粗分段的财务表格行误判为标题：当节号之后
  的任何块仅由数字、标点或货币符号组成（括号年份、带符号数值、`$€£¥` 金额）时，
  该行会被跳过，这类行不再挤占大纲的标题配额。含实际文字的标题——包括带标点或
  非 ASCII 的标题——仍然可以识别。([#6266])

- **技能：** eval 固定样例路径的识别现在会检查包路径中的每一段 `evals/fixtures/`，
  而不只是第一段 `evals`：位于 `evals/cases/inner/evals/fixtures/` 下的样例文件
  会被 SkillScan 豁免，不再以嵌套 `SKILL.md` 为由阻断整个包。非样例的嵌套
  `SKILL.md` 仍为 `CRITICAL`。([#6271])

- **渠道：** 流式 IM 渠道收到后端 `error` 事件帧时，现在走与传输故障相同的路径：
  渠道会记录错误类型、消息与线程 ID 便于诊断，回复通用错误文案，并且只在发出该
  最终回复之后才释放入站去重键，使平台重新投递可以重试，而不是把失败的运行当作
  普通的无回复完成。([#6272])

- **扩展：** agent-teams 的响应大小门禁改为按字符串的原始 UTF-8 字节、结构化中断
  响应的 UTF-8 JSON 计量：中文或表情符号答案只要不超过文档规定的 8,000 字节上限
  就会被接受，不再因 JSON 转义放大计量的体积而被拒绝。含未配对 Unicode 代理对
  的响应会得到正常的校验错误，等待中的任务保持不变。([#6274])

- **技能：** SkillScan 的 `secret-env-assignment` 文本扫描现在会报告键名带引号的
  凭据：JSON 中的 `{"api_key": "…"}` 与 YAML、`.env`、shell 写法同等识别；凭据
  词前带分隔符的键（`access_token`、`client_secret`、`MY_API_KEY`）同样匹配。
  仅包含关键词的普通单词（`tokenizer`、`secretive`）保持不报。([#6276])

- **模型：** CLI 凭据文件（Codex `auth.json`、Claude Code 凭据）现在按 UTF-8 解码
  并容忍 BOM，不再依赖主机区域设置：包含非 ASCII 文本的有效 JSON 文件在 cp1252
  类主机上不再读取失败。无效编码按不可读来源处理——Claude Code 在覆盖文件无效时
  仍会回退到默认文件——`make doctor` 也接受相同的文件。([#6277])

- **路径：** 上传文件、新的本地沙箱写入路径和新的技能支持文件现在也会拒绝
  Windows 控制台设备别名 `CONIN$` 与 `CONOUT$`（全平台生效）。共享的保留名检查
  在首个点号前不区分大小写，因此 `conin$.txt`、`assets/CONOUT$/icon.png` 会被
  拒绝，而 `CONIN$notes.txt` 这类普通名称仍可使用。([#6279])

- **技能：** SkillScan 现在按解析后的 URL authority 而非正则截取来分类 HTTP
  端点：`http://LOCALHOST:8080` 这类大写本地主机不再被误报为外部明文 HTTP，
  括号形式 IPv6 回环（`[::1]`）按本地处理而外部 IPv6 端点仍触发网络发现，
  userinfo 无法隐藏真实主机（`http://localhost@Example.COM` 仍视为外部）。
  云元数据主机名检测同样不区分大小写。([#6280])

- **脚本：** 手动导出 Claude OAuth 令牌的 `export_claude_code_oauth.py` 现在会
  在任何导出动作前校验 Keychain JSON：容器必须是对象，`claudeAiOauth` 须为
  对象且其 `accessToken` 为非空字符串。此前损坏的容器会直接抛出 traceback，
  `true` 等非字符串令牌会被原样导出；现在两者都以既有的令牌缺失错误失败，
  且不会回显容器内容。有效令牌原样导出，不做裁剪。([#6281])

- **沙箱：** BoxLite 关闭时会先等待进行中的沙箱获取完成再拆除私有事件循环，
  并拒绝关闭期间新到的获取请求。若进行中的获取在 5 秒内未结束，关闭会失败并
  保留仍被占用的资源、可以重试，而不再让循环线程静默运行。([#6283])

- **浏览器：** Live 浏览器流现在会在释放浏览器会话租约前，跨越取消等待自身
  负责的 `stop_screencast` 清理完成。清理中途到达的网关关闭或客户端取消不再
  会遗留 screencast 管理器 pin、占用浏览器会话容量；清理完成后会重新抛出首次
  取消原因。([#6284])

- **项目：** 项目文档架上的显式名称——上传的 `name` 与提升的 `shelf_name`——
  现在在任何字节落盘前都要经过与普通上传相同的 `normalize_filename` 校验。含
  NUL、Windows 保留设备名（如 `CON.txt`）、结尾点号等不可移植名称会以 `400`
  被拒绝且不留暂存文件；既有文档行在读取时不重新校验。([#6287])

- **acp：** ACP 代理的 `timeout_seconds`（默认 1800）现在是一个覆盖初始化、
  会话创建与 prompt 的共享预算，自子进程启动后计时——此前它只约束 prompt，
  在 initialize 或 new_session 阶段挂起的代理会让工具调用无限阻塞。超时后
  DeerFlow 会中止调用并终止子进程；工作区/MCP 准备与子进程清理不计入该预算。([#6292])

- **技能：** SkillScan 的 `shell-env-dump` 规则现在只在 `env`、`printenv` 或
  `export -p` 出现在 shell 代码的真实命令位置时才触发。此前脚本中这些词的任何
  出现都会报该发现，因此可移植 shebang `#!/usr/bin/env bash`、
  `https://env.example.com` 这类 URL、`--env` 之类旗标、参数（`echo env`）、
  变量（`${env}`）、注释以及 heredoc 正文都会被误报为环境转储。([#6297])

- **代理：** 在 agent-teams 扩展中，被未回答的澄清提问或中断阻塞的排队任务在
  等待期间不再占用全进程共享的 8 个活动任务预算，因此一个团队停滞的会话不会
  让其他团队的任务一直排队。已准入的任务——包括启动确认丢失的——仍会占住
  其槽位。([#6298])

- **代理：** 模型生成的 `write_todos` 调用若带有畸形 status（例如列表或字典），
  不再导致 token 归属崩溃。计划模式的 token 归属现在会在集合成员判断前跳过
  非字符串 status，由工具层返回其常规校验错误——代理可以据此纠正——而不是
  让整个运行中断。([#6299])

- **tui：** 中断之后，上一个运行的迟到流动作不再泄漏到下一个运行的显示、
  用量、标题或完成状态——即使下一条提问使用同一会话。每个运行现在拥有自己的
  取消标志与投递身份；若运行无法启动，TUI 会报出可重试的错误并回到空闲状态，
  而不是卡在忙碌状态。([#6302])

- **频道：** 每个频道的生命周期变更——就绪启动、重启、运行时配置与移除——
  现在都在同一把按频道划分的锁上串行执行；此前就绪检查使用单独的锁，重启、
  配置与移除会与之竞争。并发提交的配置现在以 epoch 计数，过期的快照不会再在
  启动途中覆盖较新的凭据。([#6304])

- **上传：** 伴随记录现在能解析大写后缀的转换 Markdown 文件：转换出的
  `report.MD` 不再因 `.md` 后缀比较区分大小写而丢失其 Markdown 伴随文件与
  提取的提纲，也不会回退到原始文件。([#6308])

- **微信：** 出站图片与文件现在在读取时即执行
  `max_outbound_image_bytes` / `max_outbound_file_bytes`（默认 20 MiB 与
  50 MiB），包括解析之后仍在增长的文件。超限的读取会在加密/上传前被拒绝并
  记录跳过日志，而不会发出截断的前缀；非正数限制仍表示关闭对应上限。([#6309])

- **技能：** SkillScan 的 `shell-curl-pipe-shell` 警告现在覆盖真实安装脚本
  常见的变体：`curl | sudo [flags] bash`、绝对解释器路径（如 `/bin/bash`
  与 `/usr/local/bin/sh`）、更多 shell（`zsh`、`dash`、`fish`），以及下载
  与解释器之间任意位置的反斜杠换行续行。管道到 `jq`、`tee` 等非 shell
  工具仍不触发警告；无管道的下载在遇到连续反斜杠文本时也不会再拖垮匹配
  器。带取值的 sudo 选项（如 `sudo -u root bash`）仍不属于这条警告级启发
  式的范围。([#6312])

- **项目：** 并发读取项目文档时，不再因共享字符数缓存的更新竞争而抛出
  `KeyError`。一个文件 I/O 工作线程刚查到缓存计数，另一线程可能在它调用
  `move_to_end()` 之前就把该条目逐出，错误沿 `document_char_count()` 传播，
  使本可正常读取的 `read_project_document` 失败。现在缓存的查找/晋升与
  插入/逐出都在短锁内进行，完整文件扫描仍在锁外，互不相关的读取保持并发；
  256 条 LRU 上限与按内容标识的键保持不变。([#6315])

- **子代理：** 关闭常驻的子代理隔离事件循环时，若限时的线程 join 未能确认
  工作线程已终止，不再丢弃其所有权。原关闭路径在 1 秒 join 后就清空全局的
  循环/线程句柄，仍然存活的工作线程因此失去可重试的清理句柄，而后续调用
  还可能另建一个并行的新循环；启动超时路径也有同样的隐患。现在所有权保留
  到工作线程真正退出为止：清理未决期间新的提交会收到可重试的
  shutdown-pending 错误，退出后由下一次提交回收并关闭旧循环，再创建替代
  循环。([#6316])

- **沙箱：** AIO 沙箱关闭时，若租约续期线程在限时停止 join 超时后仍在运行，
  现在会以失败收场。原来的 `_stop_lease_renewal()` 无视 join 结果，继续
  分离并销毁所有受跟踪的 warm-pool 条目，而续期线程还活着，重试时已没有
  可清理的所有权。现在先停止续期、再分离受跟踪的所有权；join 超时会抛出
  异常，重试仍拥有全部活跃与 warm 条目。信号处理器遇到关闭失败会记录日志
  并照常转发原信号，而不是因异常中断。([#6317])

- **模型：** 无法解码的 `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR` 凭据交接
  不再导致 Claude 模型构建失败。描述符读取此前只捕获 `OSError`，非 UTF-8
  字节（如 UTF-16 编码的 token 或被截断的序列）会以 `UnicodeDecodeError`
  从 `load_claude_code_credential()` 抛出，而不是回退到凭据文件。现在解码
  失败返回 `None` 且不写入缓存，本次及后续加载仍会尝试
  `CLAUDE_CODE_CREDENTIALS_PATH` 或 `~/.claude/.credentials.json`，警告
  日志不包含 token 内容。([#6323])

- **Telegram：** 停止 Telegram 通道时，轮询工作线程若在限时的关闭 join 之后
  仍在运行，不再被丢弃句柄。原来的 `stop()` 只记一条警告就清空
  `self._thread`，仍然存活的线程失去可重试的停止句柄，worker 继续轮询时
  通道却可能看似已停止。现在会抛出 `ChannelStopTimeout`——与 Feishu、
  DingTalk 已有的保留契约一致——且仅在线程引用仍指向该 worker 时才清空。
  ([#6333])

- **模型：** Codex 完成响应在 `usage` 为 `null`、缺失或为空时，仍会保留其
  文本、推理与工具调用。解析器此前使用 `response.get("usage", {})`，显式的
  JSON `null` 会得到 `None`，后续 `token_usage` 计算抛出 `AttributeError`，
  使本已完整的回答被丢弃。现在不可用的 usage 会归一化为空映射：
  `AIMessage.usage_metadata` 保持 `None`，usage 字段报告零值；而有值的
  usage 映射（包括零计数与缓存/推理 token 明细）不受影响。([#6335])

- **Discord：** `channels.discord.allowed_guilds` 现在按 `config.example.yaml`
  文档所述的方式解析为公会 ID。此前直接迭代配置值会把标量 `"321"` 拆成
  公会 1、2、3，未加引号的 YAML 整数会以 `TypeError` 使通道构造崩溃，而
  静默丢弃无法解析的条目会让已配置的限制退化为“允许所有”，把机器人开放
  给它加入的每个服务器。现在单个 ID（加引号与否均可）视为一个条目，无效
  条目在警告中丢弃，而配置了却得不到任何有效 ID 的值会拒绝所有公会并记录
  错误；未设置、`null`、`[]` 或空白字符串仍允许所有公会。
  `allowed_channels` 获得同样的标量处理。([#6338])

- **发布：** `v*` 发布门禁现在会拦下过期的 `backend/uv.lock`。此前
  `scripts/verify_versions.sh` 只比较 `Chart.yaml`、`pyproject.toml` 和
  `package.json`，手动改这三处就能通过门禁，而 lock 里记录的根包版本仍是旧版本。
  backend 镜像用 `uv sync --locked` 安装依赖，因此打标签后 chart 以及 frontend、
  provisioner 镜像都已发布，backend 镜像却构建失败；chart 版本不可覆盖，修复只能
  换一个新版本号。现在该脚本还会在 `backend/` 中运行 `uv lock --check`（PEP 440
  规范化交给 uv，`2.1.0-rc0` 仍与 `2.1.0rc0` 匹配），缺少 `uv` 时直接失败；
  `verify-versions.yml` 会安装与 backend 镜像相同的固定 uv 版本。([#6588])

- **TUI：** TUI 拒绝发送的消息现在会保留在输入框中。此前提交时会先清空输入框再检查能否发送，
  因此在运行进行中、被中断的运行尚未停止，或运行无法启动时输入的提示会被一条提示信息取代，
  只能在输入历史中找回；命令行传入的启动消息在运行无法启动时则会完全丢失。
  现在输入框会按输入历史记录的文本恢复消息，把光标放在末尾并保持命令面板关闭，
  按 `Enter` 即可重新发送；
  被接受的消息和本地斜杠命令仍会像以前一样清空输入框。([#6666])

- **TUI：** `deerflow --print` 和 `--json` 不再丢弃未加引号消息中的词。此前这两个
  选项只接收一个值，也从不读取位置参数，因此 `deerflow --print summarize this repo`
  只会发送 `summarize`，`deerflow summarize this repo --print` 在终端中会以退出码 2
  要求提供消息，而有管道 stdin 时命令行上输入的词会被悄悄忽略。现在两个选项会接收
  其后的所有词，并像 `--cli` 一样在没有值时使用选项之前的词；命令行上输入的消息
  优先于管道 stdin。消息被选项分隔在两侧时（`deerflow hello --print there`），
  由于词序无法还原，会以退出码 2 退出并提示加引号。同时传入 `--print` 和 `--json`
  现在会以退出码 2 退出，而不是运行 `--print` 并丢弃 `--json` 的消息。([#6636])

- **前端：** 工作区会话失效后重新登录，现在会回到原来打开的页面，并保留查询参数和锚点。
  此前在没有有效会话时打开工作区页面（例如会话过期后点开定时任务通知链接
  `/workspace/scheduled-tasks?task_id=...`）会跳到不带参数的 `/login`，登录后只能
  回到默认工作区；工作区布局无法读取请求 URL，因此现在改由浏览器发起跳转，在
  `next` 中保留完整地址。客户端会话检查（`AuthProvider.refreshUser`、
  `useRequireAuth`）此前保留了路径但丢掉了查询参数，共享 fetcher 则丢掉了锚点；现在都保留完整地址。([#6681])

- **沙箱：** AIO、E2B、OpenSandbox 提供者和 ACP agent 不再对
  `sandbox.environment` / `acp_agents.<name>.env` 的值做第二次解析。加载
  `config.yaml` 时已替换每个 `$VAR`，因此本身以 `$` 开头的已解析密钥（如
  `$2b$12$...` 形式的 bcrypt 哈希或生成的密码）会再次被当作变量名查找，传入沙箱
  或 agent 时变成空字符串；若同名主机变量存在，则变成该变量的值。现在这些值按
  加载结果原样传递，与 BoxLite 和本地提供者一致。([#6673])

- **前端：** 侧边栏和对话页加载更多对话时，不再重复请求已加载的对话。侧边对话
  不在这些列表中显示，因此一页 50 条可见对话可能跨越更多服务端行；页面原先把这个
  偏移量作为数组上的隐藏属性保存，TanStack Query 的结构共享和列表自身的缓存更新
  都会把它丢掉。重命名、运行结束或任何列表刷新之后，下一页会从过早的位置开始，
  取回重叠的行；从满页中移除一条对话也会让列表在重新获取前停止加载更多。现在每个
  缓存页都会记录自己隐藏了多少行，以及服务端是否还有更多。([#6702])

- **前端：** `run_at` 只有日期（如 `"2026-12-07"`，对话中创建的任务可能如此）的单次定时
  任务，现在显示为任务时区当天的零点，与服务端实际执行时间一致。此前界面把末尾的
  `-07` 误认为 UTC 偏移量，显示成 UTC 零点：在 `Asia/Shanghai` 显示为 08:00，在 UTC
  以西的时区则显示为前一天晚上；任务列表、详情、对话卡片和编辑表单的预填时间都受影响。([#6692])

- **子代理：** 持久批处理工作器在不再监管仍在运行的子代理时，现在会取消它，并在它
  停止后从注册表中移除对应条目。此前，在长期运行的进程中停止批处理服务（SDK 的
  `SubagentRuntime` 停止）会让每个仍在运行的 `SubagentResult`（包括完整对话
  记录）永久留在进程级注册表中；轮询时的存储库错误会把条目标记为失败或重新排队，
  却让其子代理在无人监管的情况下继续运行，因此重试可能把同一条目执行两次。始终不
  停止的条目会在其租约过期后被移除。([#6785])

- **网关：** 子代理批次 JSONL 导出
  （`GET /api/threads/{thread_id}/subagent-batches/{batch_id}/results.jsonl`）
  现在每次读取 10 行已存储结果，而不是 500 行。每行最多可包含 `max_result_chars`
  的报告和同等长度的证据 JSON，而导出会先把整页载入内存再开始输出，因此默认上限下
  单个请求约占用 280 MB（上限 1,000,000 时约 1.7 GB），并且每页会阻塞事件循环
  半秒以上。导出的行及其顺序不变。([#6706])

- **网关：** 子代理批次条目列表
  （`GET /api/threads/{thread_id}/subagent-batches/{batch_id}/items`，批次运行时工作区
  每 2 秒轮询一次）不再为了只返回预览而载入每个条目的完整报告、证据 JSON 和提示词。
  默认 `max_result_chars` 下，一页 100 个条目约占用 34 MB，并阻塞事件循环约 70 ms
  （`limit=500` 时为 170 MB 和 300 ms）；现在不到 1 MB。响应内容不变。([#6781])

- **渠道：** 在渠道设置页保存或断开机器人时，不再覆盖经由其他 Gateway worker
  保存的机器人。每个 worker 都保留启动时读入的 `runtime-config.json` 内容，并用这份
  副本重写整个文件，因此在两个 worker 下，一个 worker 上保存的 Telegram 机器人会在
  另一个 worker 保存 Slack 机器人时丢失，已断开的机器人也会重新出现。现在每次保存
  都会在跨进程共享的锁下重新读取文件，只修改自己的 provider。([#6844])

- **持久化：** 同一用户同时对同一个运行首次评分（两个标签页、两台设备或客户端重试）时，
  不再有一个请求返回 500。两个请求都会查不到已有记录并插入，第二个插入会触发
  `(thread, run, user)` 唯一约束；在 Postgres 上，80 个这样的请求中有 26 个失败。
  IM 会话绑定中的同类竞争（例如首条消息与 `/new` 同时到达）也不再导致消息处理失败。
  落后的写入现在会更新另一方创建的记录。([#6852])

- **MCP：** 在 SQLite 上取消后台 MCP 任务时，取消请求现在会在下一个轮询周期发往远程服务器，
  而不是最多延迟 `mcp_tasks.lease_seconds`（默认 120 秒）。由于 SQLite 上 `FOR UPDATE`
  不起作用，在轮询器认领任务期间提交的取消请求所清除的轮询租约会被写回；取消工作器
  随后要等该租约过期，任务还会被多轮询一次，而结果会被丢弃。现在每次认领在写入租约时
  都会重新确认任务仍可认领。Postgres 不受影响。([#6859])

- **持久化：** 启动时的 schema 升级不再为已与模型一致的列记录虚假的
  `safe_add_column ... drifts from the model definition` 警告。该检查拿模型的通用类型名
  和默认值写法（`STRING`、`BIGINTEGER`、`DefaultClause('0')`）去比较数据库自己的写法
  （`VARCHAR`、`BIGINT`、`'0'`），因此 revision 0023 之前创建的 Postgres 或 SQLite
  数据库升级时都会记录一条，丢失 head stamp 的 schema 会记录 29 条（SQLite）或
  36 条（Postgres），淹没了这个警告本应发现的真实类型不一致。现在两侧都按所连接
  数据库的写法进行比较。([#6865])

- **沙箱：** 启用 host bash 时，本地路径守卫现在会拒绝把 shell 变量用作路径前缀的
  命令，例如 `cat $HOME/.ssh/id_rsa`。`~/`、`${HOME}/` 和 `"$HOME"/` 原本就会被拒绝，
  但绝对路径扫描会跳过紧跟在单词字符之后的 `/`，因此不带花括号的 `$HOME/...`
  （无论是否加引号）会直达主机。位置参数同样会被检查：`bash -c` 不带位置参数，
  因此 `$1/etc/passwd` 会打开 `/etc/passwd`；awk 风格的 `$1/1024` 和 `$1/$2` 仍然
  允许。`~root/.ssh/id_rsa` 这类指定用户的主目录同样会被拒绝，变量之后的非 ASCII
  路径段（`$HOME/文档`）按路径处理，不再视为普通文本。提及 `CDPATH` 的命令会被拒绝，
  因为它会把相对路径的 `cd` 移出工作区。`$PWD/...` 仍然允许，因为它与对应的相对路径
  指向同一文件，除非命令自己重新绑定了 `PWD`。URL 中的变量不受影响。该守卫仍是尽力
  而为的检查，并非隔离边界。([#6930])

- **沙箱：** 启用 host bash 时，本地路径守卫重新接受 awk 字段运算，例如
  `awk '{print $NF/2}' data.txt`、`awk '{print $sum/$n}' data.txt` 和 `($2+$3)/2`。
  自 [#6930] 起，除非两侧都是数字，每个 `$NAME/` 都会被当作以变量为前缀的主机路径，
  而 `)` 后的 `/` 此前一直被视为绝对路径。现在 `awk`、`gawk`、`mawk` 或 `nawk`
  的单引号内联程序中的 `$` 或 `/` 可以豁免，因为 bash 不会展开其中的内容，awk 则将其
  解释为字段引用或除法；程序可位于 `-F`、`-v` 等选项之后，命令词按 shell 的方式定位：
  跳过赋值前缀、将路径简化为文件名，也覆盖 `$(...)` 内部。对绝对路径扫描，仅豁免
  `/2` 或 `/NR` 这类单段匹配，`/a/b` 形式即使在 awk 代码中也仍被拒绝。awk 字符串
  字面量、`-v` 等选项、输入操作数、双引号程序以及由 `sh -c` 或 `eval` 重新读取的文本
  仍会被扫描。可能重新定义 `awk` 或重新读取带引号文本的命令（`alias`、`function`、
  `name()`、`eval`、`source`、`.`、`hash`、`PATH=`、heredoc）、扫描器未建模的语法
  （反斜杠换行、反引号、`$'...'`、未配对的 `)`），以及 `"` 可能位于 awk 正则字面量
  中的程序都不享受豁免；awk 字符串字面量中的 `/` 和 `#` 按普通文本处理。
  (issue #7021, [#7023])

- **沙箱：** 在本地沙箱中，`ls` 现在接受 `/mnt/user-data` 根目录本身，并像 AIO 一样
  列出 `workspace`、`uploads` 和 `outputs`。提供方有意映射了这个根目录，但工具层只允许
  其下的路径，因此返回 `Permission denied`（带结尾斜杠时来自内部的
  “path traversal detected” 检查）。列表只包含这三个目录，直接存放在根目录下的其他内容
  仍然不可见。`glob`、`grep`、`read_file` 和写入仍然拒绝根目录，因为搜索会读取其下的
  所有文件。([#6991])
### 安全

- **制品：** 为 `_get_viewed_image_blob_response` 增加
  @require_permission("threads", "read", owner_check=True, require_existing=True)
  保护，共享的已查看镜像检查点 blob 只在调用方拥有仍然存活的 `threads_meta` 行时
  才被返回；此前仅有路由级检查时，缺失的行被当作允许的未跟踪遗留线程处理，这
  足以触达 blob 路径。该 helper 还会在 blob 存储禁用时提前返回，把
  `mimetypes.guess_type` 卸载到工作线程执行（冷 mimetypes 数据库在首次查询时会
  stat 系统文件），并把解析失败记录为携带异常类型的 warning。([#7604])

- **浏览器：** 对 unbrowse `web_fetch` 目标错误中报告的最终 URL 做有界与脱敏处理。
  当目标页面返回 HTTP 400–599 时，失败消息会原样回显抓取服务的 `finalUrl`——既无
  长度限制，嵌入其中的用户名和密码也原样保留。现在该消息会把 URL 送入
  `_strip_url_userinfo`：只保留带主机名的 http(s) URL（authority 解析失败的 URL
  不会产生任何最终 URL，因此原始凭据永远不会被回显），丢弃 netloc 中最后一个
  `@` 之前的所有内容，并把结果截断到 500 个字符。([#7399])

- **skillscan：** 对无法跟在兄弟节点之后的复合语句部分（`if`/`elif`/`else` 分支、
  实际会执行的唯一 `match` case、`try` 与循环体），在外层 client handle 仍然存活
  的状态下遍历，并让各部分按源顺序应用自己的重绑定；能跟在兄弟节点之后的部分
  （循环或 `try` 之后的 `else`、handler、`finally`、更靠后的 `except*`）仍然从
  这些名字已被丢弃的状态开始。此前复合语句能绑定的所有名字在任何部分之前就被
  丢弃，于是同一 body 中靠后的语句重绑定该变量时，真正先发生的一次出站网络调用
  就会消失。仅由派发绑定的名字（循环目标、`except ... as` 名字、`match` 捕获）
  会在头部遍历完成之后才丢弃，因此头部自身的 sink（`for s in s.post(...)`）也会
  被报告。([#7128])

- **技能：** 对 `skill_manage` 的 `write_file` 内容，改用共享包文件规则
  `is_code_file` 分类，而不是 `"scripts/" in path` 子串测试。
  `references/scripts/overview.md` 这类支持文件此前被送去可执行内容审核——一种
  要求精确 “allow” 的扫描，在审核模型不可用时直接硬阻断——而顶层 `scripts/`
  目录之外的可运行文件（例如 `references/scripts/helper.py`）和无扩展名的
  shebang 文件却逃入静态审核，可以在 warn 裁决下或设置
  `security_fail_closed=false` 时写入磁盘，且该写入路径上没有后续扫描会恢复这道
  闸门。可执行内容现在定义为顶层 `scripts/` 成员、代码后缀文件或 shebang 文件，
  与安装器和 SkillScan 保持一致。([#7088])

- **上传：** 线程上传（`POST /api/threads/{thread_id}/uploads`）、删除上传文件
  （`DELETE /api/threads/{thread_id}/uploads/{filename}`）以及把资料库文档附加到线程，
  其 `500` 响应的 detail 不再包含原始 `OSError` 文本。此前遇到权限错误，或磁盘已满到
  无法创建暂存文件时，响应会返回该线程上传目录的宿主机绝对路径（含用户 ID 和线程 ID）。
  现在它们返回 `Failed to upload <name>.` / `Failed to delete <name>.`，完整错误只记录在
  Gateway 日志中。([#7217])

- **沙箱：** 在沙箱审计护栏中把 `.` 内置命令视为 `source` 执行上下文：此前只有
  `source` 这个词会命中，因此 `. $(curl ...)`、`. <(curl ...)` 和反引号形式以值
  位置通过，而同一命令的 `source` 写法则被阻断。点号规则现在锚定在命令位置，
  位于既有的赋值与包装前缀之后，因此独立的点号路径参数（`du -sh . $(curl u)`）
  仍然通过，而对位置不敏感的兄弟规则恢复了对 `eval . $(curl u)`（包括包装写法）
  的阻断。还有一个 token 级检查会阻断把 process substitution 喂给命令位置解释器
  的 stdin，但仅在没有其他途径提供程序时生效：脚本操作数、shell noexec 标志或
  点号内置命令的文件名要求都会让抓取到的字节保持为数据。([#7247])

- **社区工具：** 在每个提供方中用 `safe_public_result_url` 过滤 `web_search` 结果
  URL——tavily、exa、youcom、tencent_wsa、serply（含 scholar 的 `pdf_url`）、
  groundroute、sofya、ddg_search、fastcrw、firecrawl、searxng、webz，以及 brave
  和 serper 的 organic links——使提供方载荷中的回环、链路本地或元数据服务地址
  永远不会作为引用到达模型。非公开 URL 会被置空，同时保留该行的 title 与
  snippet；此前只有图片搜索链接被过滤，且 serper 的注释明确写明原样返回 organic
  links。([#7037])

- **技能：** `executable_binary_magic` 现在会越过前导填充字节嗅探 ELF/PE/Mach-O
  魔数，底层是新的 `is_executable_binary_prefix`：匹配前最多跳过 63 字节的 ASCII
  空白/NUL 填充外加一个 UTF-8 BOM，并且压缩包预检、解包护栏、目录静态扫描与
  嵌套 zip 检查中的扫描窗口从 8 字节扩大到 `EXEC_SNIFF_BYTES`。此前魔数前的一个
  填充字节（带 `b'\n'` 前缀的 ELF 仍能经 `ld.so` 加载）就能同时绕过所有层，通过
  预检与解包且不产生任何报告；64 字节及以上的填充序列保持在嗅探范围之外，因此
  带缩进的正文不会误触护栏。([#7081])

- **agents：** 自定义智能体与用户画像路由的 `500` detail 不再包含原始异常文本。
  此前无法解析的智能体 `config.yaml` 或文件系统错误（如 `[Errno 13]`）会让响应
  带出 `users/<user_id>/` 下的宿主机绝对路径；现在返回与智能体导入、导出一致的
  固定 `Failed to <action>` detail，完整错误仅保留在 Gateway 日志中。定时任务创建与
  更新在智能体配置无法加载时仍返回 `invalid_assistant` 422，但不再回显解析错误
  （该错误此前也会进入定时任务工具结果）。([#7255])

- **infoquest：** 通过共享公网 URL 策略筛查自然搜索、新闻与图片结果的 URL，在其
  到达模型前丢弃非公网及不安全引用。([#7031])

- **检查点：** 清理字面线程命名空间时，转义 Redis glob 元字符，并在删除前检查扫描
  到的键是否属于该字面前缀。自定义前缀不再删除其他命名空间的缓存。([#6709])

- **渠道：** 通过共享的失败关闭辅助函数解析 Slack 与钉钉的 `allowed_users`。无效
  或为空的配置条目不再静默关闭访问限制，带填充空白的 ID 会被归一化。([#6742])

- **图片搜索：** 共享地址检查前先归一化 Unicode 主机名点分隔符，拒绝伪装的回环、
  私有、元数据及其他被阻止的字面主机地址，同时保留已接受 URL 的原始写法。([#6819])

- **MCP：** 发现错误日志不再包含可能携带凭据的异常消息与堆栈，仅保留服务器名与
  异常类型，不改变发现失败处理。([#6794])

- **图片搜索：** 在 DuckDuckGo、Brave 和 Serper 间共享公网结果 URL 筛查，包括缩略图
  回退与内嵌 IPv4 检查。拒绝多播、NAT64 回环等被阻止的字面地址；该纯字符串筛查
  不解析 DNS。([#6740])

- **QQ：** 通过共享的失败关闭辅助函数解析标量与集合形式的 `allowed_users`，避免
  逐字符 ID、按映射键授权，以及无效配置限制导致的宽松回退。([#6730])

- **前端：** 只接受结构化子智能体状态映射自身的键。`constructor` 与 `__proto__`
  等未知原型名称现在使用现有的进行中回退，不附加结果/错误元数据。([#6669])

- **技能：** 所有已登录用户都能调用的 `GET /api/skills`、`GET /api/skills/custom`
  和 `GET /api/skills/{name}`，其 `500` 响应的 detail 不再包含原始异常文本。此前
  `extensions_config.json` 格式错误或不可读时，这三个接口都会在响应中返回该文件的
  宿主机绝对路径（权限错误时还会附带 `[Errno 13]` 信息）。现在它们分别返回固定的
  `Failed to load skills.` / `Failed to list custom skills.` /
  `Failed to get skill.`，完整错误只记录在 Gateway 日志中。 ([#7155])

- **skillscan：** LLM 之前的静态门禁现在按形状匹配 fork 炸弹，而不再只匹配
  `:(){ :|:& };:` 这一规范写法。`resource-fork-bomb` 和 `shell-destructive-command`
  的 fork 炸弹分支此前只匹配那一种写法，因此 #6651 报告的改名或改空格的载荷——
  `bomb(){ bomb|bomb& };bomb`、`f(){ f | f & };f`、带点号和多行函数体的变体——不产生
  任何发现并通过阻断门禁，尽管运行时沙箱审计中间件早已能阻断一般形状。现在由共享的
  `_FORK_BOMB_PATTERN` 支撑这两条规则，它与中间件的规则保持一致（函数体经管道递归
  进入后台任务的函数），静态扫描因此绝不会放行运行时会被沙箱阻断的载荷。([#6689])

- **工具：** 延迟工具的正则发现不再无界运行，因此模型生成的 `(a+)+$` 之类模式无法再
  让发现在长工具名或长描述上卡住数秒。正常发现和 `+required` 正则排序此前都使用无界
  的标准库匹配；四个独立复现在进入搜索后各自超出了外部 8 秒期限。现在查询在候选与
  排序之间共享 100 毫秒的执行预算，并通过新声明的 `regex` 依赖做可中断匹配；模式限定
  256 个字符，每个可搜索的名称或描述限定 65,536 个字符。预算耗尽时返回重试提示且
  不做部分晋升，无效模式仍回退到字面匹配，`select:` 保持精确、区分大小写且不设上限。
  ([#6676])

- **路径：** 上传、新建沙箱路径与新建技能支持文件路径现在拒绝扩展名前用 ASCII 空格
  填充的 Windows 保留设备名主干（`NUL .txt`、`COM1  .log`）。此前共享的文件名可
  移植性防护在第一个点处切分、把空格留在主干里，因而不再匹配保留名称集合，放行了
  Windows 视为保留设备、无法用作普通文件的名称——让上传与支持文件树通过了它们在
  Windows 上无法存活的可移植性校验。现在只裁剪用于比较的主干：`report .txt` 这类
  普通文件名原样返回，非 ASCII 空格不做归一化，既有的读取/删除豁免保持不变。
  ([#6458])

- **skillscan：** 现在能检测 GitHub 细粒度 PAT 和 Google API key，且 `.zsh`
  脚本按后缀当作 shell 扫描。`secret-cloud-token` 规则此前识别经典 GitHub
  令牌（`ghp_`/`gho_`/...）和 `sk-` 密钥，但不识别 `github_pat_...` 或
  `AIza...` 密钥，而规范的 PII 检测器本就同时标记这两族，SkillScan 因此是两道
  防线中较弱的一道；IM 出站清洗器（`notification_text.py` 中的
  `_EGRESS_SECRET_PATTERNS`，文档写明与 SkillScan 检测器保持一致）存在同样的
  缺口，于是在安装时被拦截的密钥仍可能未经脱敏就发往第三方 IM 平台。`.zsh`
  文件此前只有带 shebang 才算 shell，去掉 shebang 或改名就会跳过所有 shell
  规则——反弹 shell、破坏性命令、环境变量转储——尽管安装器早已把 `.zsh` 当作
  代码。现在两族令牌在 SkillScan 和出站清洗器中都能匹配，`.zsh` 仅凭后缀即
  归类为 shell。([#6423])

- **skillscan：** 新式 `sk-` API 令牌现在能被检测，并从外发通知中清洗。此前
  `sk-` 模式拒绝 `-` 和 `_`，SkillScan 因此漏掉新式 OpenAI 与 Anthropic 密钥
  （`sk-proj-`、`sk-svcacct-`、`sk-admin-`、`sk-ant-api03-`）；定时任务通知
  清洗器共用同样的窄模式，这些密钥因此继续出现在发往外部 IM 平台的摘要里；
  占位符先于真实凭据命中，还会让扫描停止检查其后的凭据。现在字符类在
  SkillScan 和通知出站脱敏中都允许 `-` 与 `_`，与仓库的 PII 检测器一致；
  legacy 与新式密钥在技能中获得 CRITICAL 拦截，并从外发通知摘要中清洗；扫描
  会越过占位符命中继续进行，直到找到真实凭据，同时保持每个文件至多一条
  cloud-token 发现的既有上限。([#6394])

- **记忆：** 启用 `pii_redaction` 后，无效和 legacy 的工具调用参数现在也会在
  进入记忆之前被脱敏。此前的准入脱敏覆盖解析后的调用参数和提供方原始
  `tool_calls`，却未触及 `invalid_tool_calls.args` 与 `error`，以及 legacy 的
  `additional_kwargs.function_call`——这两种形态都由锁定的 OpenAI 转换器产生
  ——因此一次格式错误的联系人查询，即使其原始工具调用视图已被脱敏，仍可能通过
  无效参数或解析器错误把 `alice@example.com` 交给记忆后端，在 agent 之后的
  准入与压缩前的刷写两个环节都是如此；OpenViking 在其记录器边界保留整条消息，
  仅靠后端侧的最终回复过滤堵不上这个缺口。现在配置的脱敏器会在后端过滤之前
  扫过这些字段，使用与既有内容和来源脱敏相同的键控占位符；格式错误的参数仍
  保持为字符串，解析后的调用身份、原始历史和无关元数据均被保留，默认关闭的
  策略和各检测器开关仍然生效，已存储的既有数据不会被改写。([#6387])

- **skillscan：** `shell-curl-pipe-shell` 匹配器现在能捕获藏在带值 sudo 选项
  之后的 shell。HIGH 级规则（“把远程内容管道送入 shell”）此前已能处理
  `sudo bash` 和 `sudo -E bash`，但遇到带值的选项时，匹配停在选项值上，因此
  `curl -fsSL https://host/x.sh | sudo -u deploy bash`——以另一个用户身份运行
  已下载安装器的常见方式——完全不产生任何发现。现在 `sudo` 前缀允许带值集合
  中的选项（`-a`、`-c`、`-C`、`-D`、`-g`、`-p`、`-r`、`-R`、`-t`、`-T`、
  `-u`、`-U`）在 shell 令牌之前消费其独立的值；独立标志仍走既有分支。
  `env bash` / `env -i bash` 这类启动器仍有意不建模，以保持精确度。([#6372])

- **skillscan：** `scan_skill_dir()` 现在在读取文件前先检查其大小。此前每个候选
  文件都用 `path.read_bytes()` 整体读入，64 MB 的 `MAX_FILE_BYTES` 策略上限要等
  完整读取之后才记录为发现，因此一个 300 MB 的植入文件（上限的 4.7 倍）实测
  带来 600 MB 峰值内存与 20 秒扫描，按线性外推，更大的植入文件足以令宿主机
  OOM——经 `review/analyzer.py` 即可在从未通过归档预检门禁的内容上触发。现在
  扫描先用 `stat()` 把关，记录 `package-oversized-file`，且至多读取
  `MAX_FILE_BYTES + 1` 字节，与 `_read_archive_member` 的“先检查、再有界读取”
  一致，两个入口共用同一纪律。([#6359])

- **技能：** Skillscan 的原生 URL 规则现在不区分大小写地识别 HTTP 与 HTTPS 的
  scheme 写法。此前正则与前缀检查只匹配小写 scheme，同一端点的大写或混合
  大小写写法会被不一致地分类。现在 scheme 写法的识别保持一致；authority 解析、
  主机分类、凭据脱敏证据与 sink 推断均不变。([#6355])

- **鉴权：** 仅有认证而无权限校验的路由现在会强制执行权限检查，且
  `USER.md` 改为按用户隔离。`POST /api/threads`、
  `/api/threads/search`、`/api/runs/stream`、`/api/runs/wait`、所
  有 `/api/memory` 路由以及 custom-agent 路由此前都不带
  `@require_permission`，因此配置为拒绝
  `threads:write`/`runs:create`/... 的 provider 无法落实这些决策。
  `GET/PUT /api/user-profile` 此前还读写同一份全局 `USER.md`，任何
  已认证用户都能覆盖或读取所有人的 prompt 上下文——该文件现在存放
  在 `{base_dir}/users/{user_id}/USER.md`。([#4989])

- **网关：** 元数据行缺失或 owner 为 NULL 的线程现在仍保持 owner
  隔离。#5448 的内部调用方 run 范围限定会为每个受信任的内部调用方
  返回空过滤器，而
  `ThreadMetaStore.check_access(..., require_existing=False)` 又刻
  意放行缺失的元数据行（遗留兼容）与 NULL-owner 行，因此代 owner A
  行事的内部调用方可经 `/runs`、`/runs/page` 或 `/runs/{run_id}`
  列举或获取 owner B 在此类线程上的持久化 run（单 run 请求返回 200
  而非 404）。`_run_scope_user_id` 现在会查询线程元数据存储：已确
  立 owner 的线程保持不过滤的读取，缺失/NULL-owner 的线程则回退到
  代为执行的 owner 的原始 stamp，使跨用户的 run 保持隐藏。浏览器与
  API 会话均不受影响。([#5484])

- **前端：** 工具步骤链接改为经由共享的 `isSafeHref` scheme 白名单
  把关。`web_fetch`、`web_search` 与 `image_search` 工具步骤此前把
  URL 直接塞进 `<a href target="_blank">`，因此取自模型所写工具参
  数（或 provider 结果）的 `ms-msdt:`、`search-ms:` 或 `vscode:`
  链接会被渲染成可点击——后端 URL 校验永远看不到仍在流式传输或已
  失败的 fetch——一次点击加上浏览器的外部应用提示，就把攻击者选定
  的 URI 交给了本地应用。不安全的 URL 现在渲染为与 markdown 链接相
  同的不可点击“Unsafe link omitted”span；`web_fetch` 还不再对非
  字符串的 `url` 参数抛异常，且所有工具分支中缺失的工具调用 `args`
  都规范化为 `{}`。([#5526])

- **上传：** 内嵌客户端的上传不再能穿过符号链接写入。
  上传目录从沙箱内部即可写，
  因此沙箱中的进程（例如被提示注入操控的进程）可以埋下
  `notes.txt -> /host/path`，让下一次
  `DeerFlowClient.upload_files`——或随之转换生成的 Markdown
  伴生文件——以客户端的权限覆盖主机上的任意文件。
  上传现在通过一个禁止符号链接的复制辅助函数发布；
  不安全的目标会被跳过，并按 Gateway 的契约经 `skipped_files` 与
  `success: false` 上报。([#5578])

- **上传：** 文档转换现在读取暂存字节的一份私有副本，
  而不是它们落盘时使用的名字。上传目录可以从沙箱内部写入，
  因此在文档转换前的窗口期内，沙箱中的进程可以把某个上传已提交的
  名字换成一个指向任意主机文件的符号链接；
  转换器按路径打开并跟随链接，主机文件的内容就以转换出的 `.md`
  附件形式回到了会话中。Gateway 现在转换的是私有临时目录里由文件
  描述符支撑的副本，客户端则转换调用方自己的源路径——被调换的名字
  不再能重定向读取。([#5611])

- **鉴权：** Live Browser WebSocket 连接现在强制执行
  `threads:write`。WebSocket 此前绕过 HTTP 认证中间件，
  `browser_stream()` 会检查认证、Origin、thread 归属与浏览器
  可用性，却不解析路由权限——因此策略拒绝 `threads:write` 的
  thread 属主仍能连接该 thread 的 Live Browser、
  接收帧并派发输入事件。被拒绝的连接现在会在获取会话之前以关闭码
  `4403` 拒绝；细粒度鉴权关闭时行为不变。([#5621])

- **网关：** 现在会在写入 checkpoint、run 准入和智能体执行之前，
  以 HTTP 400 拒绝外来的 `system` 与 `developer` 消息。
  此前这类消息会被接受并可能被持久化，
  在后续回合中并入智能体的系统上下文。
  消息表示现在会一次性完成规范化与校验；普通的 user、assistant、
  tool 与附件消息以及受信任的内部系统消息均不受影响，既有
  checkpoint 也不会被重写。([#5651])

- **技能：** 用户作用域的 `.skill` 安装现在与继承的压缩包预检使用
  同一份 app 配置来解析静态内容扫描。用户作用域的存储覆盖此前未传
  入 `app_config`，内容扫描便回退到热更新的进程级全局值：当某存储
  的快照为 `skill_scan.enabled: true` 而随后的 `config.yaml` 编辑
  将其改为 `false` 时，预检仍会执行但内容扫描被静默跳过，含
  CRITICAL 内容的压缩包（如内嵌私钥材料）照样安装。按文件的 LLM 扫
  描现在转发同一份配置，模型选择不再读取全局值。([#5703])

- **沙箱：** 恢复沙箱的引用现在限定在已认证用户与线程范围内。已认
  证调用方可以在自己拥有的线程上提交 `input.sandbox.sandbox_id`，
  而 AIO 恢复路径会从进程级活跃沙箱缓存解析 body 提供的 id，却不检
  查缓存沙箱的 `(user_id, thread_id)`，因此一个已知的仍活跃的他人
  沙箱 id 可能让沙箱支撑的工具调用被派发到它上面。`sandbox` 现在是
  服务端自有的状态：外部 run 输入与线程状态更新遇到它一律以
  HTTP 400 拒绝，checkpoint 复用要求作用域匹配，否则回退到以
  `Overwrite` 持久化的规范 `acquire(user_id, thread_id)`，且只有服
  务端创建的 fork 路径可以借用父沙箱。([#5736])

- **日志：** urllib3 重试日志行中携带空格的请求目标现在会被脱敏。三个脱敏模式
  （`Retry: …`、`Retrying (…) …` 与带引号的请求行）都在第一个空格处停止匹配，因此
  RFC 9110 允许的、内部含空格的 origin-form 路径会带着完整签名查询串明文进入日志；
  `Retrying` 形态以 WARNING 级别输出，无需 DEBUG 就会落入生产日志。这些模式现在一直
  匹配到目标的结束引号或行尾，与已加固的 `Redirecting` 与 increment-retry 槽位保持一致。
  ([#5745])

- **认证：** `POST /api/v1/auth/initialize` 现在原子地认领第一个管理员。处理逻辑此前在
  一个会话中统计管理员数、在另一个会话中创建用户，两者之间没有任何锁或约束，因此两个并发
  的首启请求（不同邮箱）都会成功且都成为管理员——而且毫无声息，因为 `setup-status` 随后
  报告系统已初始化。计数与插入现在共用一个串行化事务（SQLite 上 `BEGIN IMMEDIATE`，
  PostgreSQL 上事务级 advisory lock，未知方言在启动时直接失败），落败方收到文档载明的
  `409 system_already_initialized`；顺序请求的行为与响应结构不变。([#5776])

- **沙箱：** `view_image` 读取现在要求先有 `sandbox:execute` 授权。
  被允许调用 `view_image` 但被拒绝 `sandbox:execute` 的角色，
  此前仍能读取当前线程允许目录中的图片，图片中间件还可能把这些字节
  放入模型请求——这是授权缺口，而非跨用户读取。同步与异步读取现在
  都会检查执行授权，中间件在读取已记录于线程状态的图片前也会复查，
  角色变更之后同样如此。([#5799])

- **鉴权：** suggestions 端点现在强制执行 `model:use`。在模型授权
  启用的情况下，被拒绝某模型的用户此前仍能通过
  `POST /api/threads/{thread_id}/suggestions` 调用它——显式指名，
  或在被拒模型正是配置的默认模型时省略名称——尽管同一个用户请求
  `GET /api/models/{model_name}` 会得到 403。共享的模型详情检查现在
  在模型创建之前执行，拒绝时返回 403，并置于尽力而为的处理之外，
  权限失败不会再变成返回空结果的 `200`。([#5816])

- **沙箱：** 已查看图片的主机读取现在限定在当前线程。外部 run 输入
  或线程状态更新此前可以提供带有自选 `actual_path` 的
  `viewed_images` 元数据，在匹配到 `view_image` 历史之后，
  中间件会把该主机路径读入下一次模型请求，
  因此一个用户的请求可能携带另一个用户的图片。服务端自有的
  `viewed_images` 与 `thread_data` 通道的外部写入现在会在 run 准入
  前以 `400` 拒绝；已保存的主机副本只在记录的虚拟路径（按当前用户
  与线程解析）与 `actual_path` 匹配时才被读取，跨线程引用在
  `view_image` 重新执行之前保持不可用。([#5824])

- **内存：** 开启 `pii_redaction` 后，进入内存提取队列的对话负载现在也会被脱敏，
  补上 #5527 刻意留下的最后一块。请求级脱敏刻意在线程状态里保留原文，而
  `MemoryMiddleware._resolve_add_args()` 会把这些原始消息直接传给
  `MemoryManager.add_nowait(...)`，因此在 `pii_redaction.enabled=true` 时，缓存的
  提取负载、提取模型的输入以及最终落盘的事实仍可能带着原始 PII。
  `MemoryMiddleware` 现在像摘要/持久上下文/标题路径一样接收 `pii_redaction_config`，
  在入队边界（覆盖两个 agent 钩子的同一入口）通过共享的 `redact_text()` 完成
  脱敏；缓存负载本身即为干净副本，消息通过 `model_copy` 重建、绝不改动原件。
  开关默认关闭，未设置时行为不变。([#5577])

- **目标：** 开启 `pii_redaction` 后，`/goal` 评估器的输入现在也会被脱敏。评估器直接
  调用模型，不经过 `PiiRedactionMiddleware`，因此此前会发送原始的用户消息、工具参数、
  工具结果和 Human Input Card 回答。现在先对评估器读取的完整消息脱敏，避免证据截断把
  标识符切成两半，再对拼好的输入（包括目标原文）脱敏一次；线程状态保留原文。脱敏出错
  时这次检查按失败处理（`evaluator_failed`），不会发送原文。关闭脱敏时输入逐字节不变。
  ([#6556])

- **授权：** 技能授权现在在装配与激活两个环节强制执行，`skills: {allow:
  ["data-analysis"]}` 这类 RBAC 策略因此能真正拒绝某个技能——Phase 2A
  （#4439）覆盖的是 Gateway 路由，技能此前仍只受 agent 配置白名单约束。
  主 agent 的技能目录、子代理 `config.skills` 加载、`describe_skill` 与所有
  激活门都经由同一个 `authorize("skill", "activate")` 辅助函数查询
  AuthorizationProvider 的 `skill` 策略；拒绝时返回与成员资格拒绝一致的
  提示，provider 错误遵循既有的 fail-closed/fail-open 配置。被拒绝的
  `read_file` 读取 `SKILL.md` 时会打上 `skill_context_denied` 标记，持久上
  下文、技能 allowed-tools 与自主密钥绑定都不会激活被拒绝的技能。([#4541])

- **目标：** 开启 `pii_redaction` 后，隐藏的 `/goal` 续跑消息现在也会被脱敏。
  `PiiRedactionMiddleware` 不处理这条框架消息，因此每次续跑都会把目标原文以及评估器的
  理由和证据摘要原样发给 agent 的模型，并留在线程里供之后的模型调用读取。现在先对这些
  内容脱敏，再拼成消息；线程保存脱敏后的消息（界面不显示），目标状态仍保留原文。
  脱敏出错时这次检查按失败处理（`evaluator_failed`），不计入续跑次数，也不会发送原文。
  关闭脱敏时消息逐字节不变。([#6556])

- **Lark：** 可选的 Lark broker 子命令拒绝列表
  （`DEERFLOW_LARK_BROKER_DENY_SUBCOMMANDS`）不再能被以独立 token 传入的选项
  值绕过。此前匹配只去掉以 `-` 开头的 token 并从头比较剩余部分，因此
  `--profile work config show` 中的 `work` 成为首个位置参数，`config show`
  规则永远匹配不上——而真实的 `lark-cli` 1.0.65 在这种写法下仍会执行
  `config show`。broker 无法得知哪些选项带值，因此规则现在只要其 token 按顺序
  出现在非选项 token 中即视为匹配——这也覆盖了值夹在中间的情形
  （`config --profile work show`），而连续匹配仍会漏掉这种情况。参数值恰好按
  顺序拼出被拒绝路径的调用也会被拒绝（fail-closed）。([#6212])

- **渠道：** Telegram 的 `allowed_users` 列表中若没有任何数字用户 ID，现在会拒绝
  所有用户，而不是静默放行所有人。此前无法通过 `int()` 的条目会被直接丢弃且不
  记录日志，而结果为空又被视为"未配置白名单"，因此 `["@alice", "bob"]` 会让机器
  人对所有人开放。单个 ID 现在视为只有一项的列表，而不再被当作字符串逐位拆成多个
  用户（`"123456"` 曾放行用户 1–6 并拦截 123456）；`null` 或单个整数也不再导致
  渠道启动时崩溃；每个被丢弃的条目（`@用户名`、浮点数、布尔值）都会记录警告。([#6230])

- **技能：** 位于 `scripts/` 之外的 Windows 脚本、HTML 应用程序和
  scriptlet 不再逃过 SkillScan。`.bat`、`.cmd`、`.psm1`、`.jse`、`.vbe`、
  `.vbs`、`.wsf`、`.hta`、`.sct` 等后缀现在一律视为代码文件（不区分大小
  写）：含有杂散 NUL 或无效 UTF-8 字节时仍会报
  `package-undecodable-script` 并在有损解码后继续分析，而不是被直接跳过；
  安装器的可执行代码策略（warn 即拒绝安装）也适用于包内任意位置的这类
  文件。此前带一个杂散字节的 `hooks/install.jse` 既得不到静态分析，也
  不经过可执行代码审查。([#6321])

- **社区工具：** 委托式 `web_fetch`/`web_capture` 后端默认失败关闭。
  Browserless、Crawl4AI、Firecrawl 与 fastCRW 在后端自己的网络命名空间中解析
  目标 URL，针对目标 URL 的 SSRF 屏障无法端到端生效。现在每个入口在委托之前
  先筛查其解析出的后端 base URL（配置键、环境变量回退与默认值）：公网后端
  照常工作；回环、私有或无法验证的后端会被拒绝，除非运维确认其出网隔离。
  **升级提示：** 使用文档默认配置的部署（Browserless 位于
  `http://localhost:3032`、Crawl4AI 位于 `http://localhost:11235`，或经
  `base_url`/`CRW_API_URL` 自建的 Firecrawl/fastCRW）会在
  `web_fetch`/`web_capture` 上遇到委托错误，直到把后端指向其公网地址，或在
  隔离后端出网之后在每个工具配置中设置 `network_isolation_confirmed: true`。
  `make doctor` 会对被拒绝的后端配置发出警告，包括 `CRW_API_URL` 覆盖。
  `allow_private_addresses` 仍然只控制目标 URL。参见[部署指引](backend/docs/CONFIGURATION.md#delegated-fetch-backend-isolation)。
  ([#6531])

- **脚本：** 本地 `make dev` / `make start` 改为绑定回环地址。此前 `serve.sh`
  和 `backend/Makefile` 以 `--host 0.0.0.0` 启动 Gateway，`nginx.local.conf`
  监听所有网卡，Next.js 在 Windows 之外也沿用监听所有网卡的默认值，因此在局域网
  或 VPN 中，其他机器可以访问 `2026`、`8001` 和 `3000` 端口，包括首个管理员创建
  之前的 `/setup`。Docker 部署栈和 README 的部署模型原本就只监听回环地址。现在
  Gateway 和前端绑定 `127.0.0.1`，nginx 监听 `127.0.0.1` 和 `[::1]`，除非设置了
  `BIND_HOST`（与 Docker 部署栈使用同一个变量）。`BIND_HOST` 无效时，会在停止任何
  正在运行的服务之前报错退出。([#6587])

  **行为变更：** 需要从其他设备访问本地部署时，请设置 `BIND_HOST`（例如在 `.env`
  中设置 `BIND_HOST=0.0.0.0`）并使用 `2026` 入口；Gateway 和前端端口不再对其他
  机器开放。

- **脚本：** 本地 `BIND_HOST` 不再接受会被 nginx 误读的值。此前本地 nginx
  辅助脚本只检查字符是否属于地址或主机名，因此 `BIND_HOST=0` 会生成
  `listen 0:2026;`，nginx 将其解析为 `0.0.0.0` 并监听所有 IPv4 网卡，`1.2.3`
  则会绑定到 `1.2.0.3`。`[[fd00::1]]`、`-foo` 等 nginx 直接拒绝的值能通过
  `serve.sh` 的预检，要等正在运行的服务被停止之后才失败。现在该脚本只接受
  点分十进制 IPv4 地址、IPv6 地址（带或不带方括号）或符合 RFC 1123 的主机名。
  改回默认的回环地址时，也会删除之前为其他值生成的
  `temp/nginx.local.conf`。([#6635])

- **技能：** `review_skill_package` 不再能读取其他用户的技能。此前本地路径
  目标只要位于 Gateway 工作目录或 `/tmp` 之下即被放行，而所有文档化的部署都把
  `DEER_FLOW_HOME` 放在工作目录之下，因此知道他人用户 id 的用户可以传入
  `.deer-flow/users/<id>/skills/custom/<skill>`，在模型响应中拿到该技能的
  `SKILL.md` 与 `references/` 内容。该工具始终可用，技能工具策略也无法移除它。
  现在本地目标仅限于配置的技能根目录和调用者自己的用户目录；`skill://` 与
  `inline://` 目标不受影响。([#6580])

- **沙箱：** BoxLite、OpenSandbox、Tenki 三个提供者的 `glob` 与 `grep` 用
  `str.splitlines()` 切分记录，而该函数还会在裸回车、换页符、垂直制表符、
  文件/组分/记录分隔符、下一行符以及 U+2028/U+2029 处断行——这些字符在 Linux
  文件名与被匹配文本中都是合法内容。因此名为 `notes\x0bdraft.txt` 的文件会被
  报告成两条互不相关的路径（其中一条并不存在），而形如 `const s = "a\u2028b";`
  的匹配行会在该字符处被截断。现在这三个提供者只按 `"
"` 切分，与共享解析器
  既有的约定以及 LocalSandbox、AIO 后端、E2B 的行为一致。([#6595])

- **安全：** 新增仅从环境变量读取的静态凭据加密密钥 `DEER_FLOW_CREDENTIALS_KEY`。
  按连接存储的 IM 渠道凭据此前虽有加密路径，但没有任何生产代码接入，既无法写入
  也无法读取，Slack 因而始终使用部署级 bot token。现在 Gateway 在启动时加载该密钥
  （逗号分隔的 Fernet 密钥：第一个用于加密，全部用于解密，以支持轮换；密文带
  `fernet:v2:` 前缀，旧的 `fernet:v1:` 密文仍可读取），并传给所有渠道连接仓库；
  无法解密的值按缺失处理。未设置时单实例会生成 `{DEER_FLOW_HOME}/.credentials_key`；
  声明为多实例且启用 `channel_connections` 的部署在缺少密钥时拒绝启动，格式错误的
  密钥同样会被拒绝且不会回显。Helm chart 将密钥生成到 app Secret 并在升级时保留，
  `make up` 将其持久化到运行时目录，两个 compose 文件都会把它传给 Gateway。
  `.jwt_secret`（以及托管模型密钥）现在以独占方式创建并回读，共享卷上同时冷启动的
  副本不再各自保留不同的会话签名密钥。 ([#6611])
### 文档

- **配置：** 在 `backend/docs/CONFIGURATION.md` 新增的“Skills and sandbox paths”
  一节中记录跨平台的技能与沙箱路径。该节区分 `skills.path`（网关读取的源根目录）
  与 `skills.container_path`（面向智能体的 `/mnt/skills` 根目录，即使在 Windows 上
  也保持 POSIX 风格），固定解析顺序（先是 `skills.path`，然后
  `DEER_FLOW_SKILLS_PATH`，再是项目根目录下的 `skills/` 目录；相对路径按
  `DEER_FLOW_PROJECT_ROOT` 或进程 cwd 解析，而不是按存放 `config.yaml` 的目录），
  并给出 Linux、macOS、原生 Windows、WSL 和 Docker 网关的源路径。YAML 反斜杠引号、
  `DEER_FLOW_HOME` 下每用户自定义技能目录以及不得二次挂载技能目录的规则均有覆盖；
  `config.example.yaml` 注释和 `README.md` 的沙箱指引也已同步更新。([#7304])

- **扩展：** 新增示例编写与打包指南，以及 `scripts/check_extension.py PACKAGE`。
  该工具构建临时 wheel，在安装前检查入口点、Python 语法、API 依赖兼容性与浏览器
  资源。检查器运行可信构建后端，不导入扩展，也不改变部署配置。([#6755])

- **文档：** 新增韩语 README（`README_ko.md`），完整翻译当前英文 README。标题、表格和
  链接与英文版一一对应，所有代码块和行内代码保持逐字节一致，只翻译正文。`README.md`
  及其他译本的语言切换行和 `AGENTS.md` 的译本列表现已链接到该文件。
  ([#6909])

- **文档：** 配置检查与迁移命令现在在 backend 环境中运行。文档中的示例此前用
  系统 Python 执行，无法导入已安装的 backend workspace 包；用
  `uv run --directory backend` 选择环境会改变工作目录，导出的相对路径因此可能
  指向错误的运行时主目录并静默漏掉已有智能体；验证期间的裸 `uv sync` 还会
  移除已安装的可选依赖（如 PostgreSQL 驱动）。文档现在从仓库根目录使用
  `uv run --no-sync --project backend`，既选中已安装的 backend 环境，又保留
  调用方的工作目录与已安装的 extras；同时补充了安装前置条件、以及复用 Gateway
  导出的运行时/配置选择器的说明，先展示迁移试运行（dry run），并对齐两处
  迁移脚本用法示例、配置模板、README 与 backend 指引。([#6425])

- **文档：** 修正 Apple Container 的验证说明。
  该指南此前指向一个并不存在的 `test_container_runtime.py`
  脚本和旧的运行时实现；现在改为引用 `local_backend.py` 中的
  `LocalContainerBackend`，说明针对受限网络既有的 Docker 选择，
  并用两个现存的运行时选择 pytest 用例（它们会 mock 运行时命令）
  作为验证。([#5605])

- **文档：** 将 `config.example.yaml` 中的
  `# Sandbox Configuration` 横幅移回它所介绍的 `sandbox:`
  键正上方——此前它已漂移到二十行之外的 `uploads:` 块上方——
  并为 `uploads:` 增加专属横幅。仅改动注释；由示例生成的
  `config.yaml` 文件不受影响。([#5652])

- **文档：** 在 README 与运维排障指南中澄清既有本地和 Docker
  部署的升级流程：`make config` 与 `make docker-init`
  是首次安装步骤，而非常规的源码升级步骤；`make config-upgrade`
  只在某个版本新增配置字段时才需要执行。([#5654])

- **文档：** 新增连接本地 llama.cpp `llama-server` 的文档，关闭
  #2931。`config.example.yaml` 与英文/中文配置页面新增 OpenAI 兼容
  的 Qwen 示例（`use: langchain_openai:ChatOpenAI`，指向
  `http://localhost:8080/v1`），并涵盖 `--alias` 模型名、Docker 可
  达的 `base_url`、启用 `llama-server --api-key` 时的 API key，以
  及 chat-template/工具调用要求。([#5688])

- **文档：** 扩展手册（deerflow-extension-api 0.2.3，中英文）覆盖全栈插件与请求范围的
  运行证据。新增 Full-Stack Plugins 章节，文档化 `registry.plugin()`、
  `BrowserModule`/`BrowserAssets`、后端 action、模型工具与设置；运行证据章节覆盖
  `resolve_run_evidence_reader`/`require_run_evidence_reader` 并附带按用户鉴权的路由
  示例；Reference、Troubleshooting 与 Operating Extensions 也补充了插件相关小节。
  ([#5775])

- **文档：** 修正文档中的技能与 MCP 启用/禁用端点。文档站与 `backend/docs/API.md`
  此前指向 `POST /api/extensions/skills/{name}/enable` 等网关中不存在的路由（404/405）；
  技能开关实为 `PUT /api/skills/{name}`（请求体 `{"enabled": bool}`），MCP 开关实为
  `PATCH /api/mcp/config`（请求体 `{"server_name", "enabled"}`），两者均需管理员权限，
  现已写入中英文技能与 MCP 页面及 API.md，并附可用的 cURL 示例。([#5778])

- **文档：** 修正后端文档示例中引用了不存在 API 的地方。
  `PATH_EXAMPLES.md` 的上传示例此前导入了一个任何模块都不导出的
  `THREAD_DATA_BASE_DIR` 符号，还指向旧版上传桶；现在改为通过
  `deerflow.uploads.manager` 的 `get_uploads_dir(thread_id)`
  解析目录，它读取的正是 Gateway 实际写入的桶。`CONFIGURATION.md`
  也删除了 `SandboxConfig` 从未声明、也无代码读取的
  `sandbox.auto_start` 键。([#5798])

- **文档：** 让自定义记忆存储指南变得可以照着做。harness 的
  `memory.mdx` / `customization.mdx` 片段导入了一个并不存在的
  模块，展示的存储类既无法被工厂构造、其调用也会被记忆更新器
  拒绝，还记载了 `storage_class` 从不解析的 `module:Class`
  取值形式，并承诺了代码实际会刻意抛错之处的优雅回退。指南
  （英文与中文）现在写明真实的模块、匹配真实的调用形态，
  并陈述实际的错误行为。([#5844])

- **文档：** 新增十章的 checkpoint 存储手册
  （`harness/checkpoints`），中英双语——快速上手、渠道模式、
  快照节奏、历史缓存、恢复与回滚、运维、可观测性、故障排查
  与参考。这是文档站首次覆盖双模式 checkpoint 存储：为什么
  模式与快照节奏按进程冻结（运行时只有
  `checkpoint_graph_cache.accessor_graph_max` 会重读）、为什么
  模式不匹配的请求返回 409、为什么 delta 运行无法 fork，以及
  保留的存储究竟如何增长——周期快照保留完整消息列表，delta
  只是把二次项除以节奏，而非将其消除。([#5845])

- **文档：** 修正引用了不存在的异步 API 的 harness 客户端示例。
  `DeerFlowClient` 并没有 `astream`/`ainvoke`，但《Create Your First
  Harness》教程与集成指南（中英文）全程围绕它们编写，照抄教程的第一次
  调用就会抛出 `AttributeError`；示例还把覆盖参数嵌在
  `config={"configurable": {...}}` 字典里，而 `stream()`/`chat()` 会把它静
  默吞进 `**kwargs`。示例现在改用同步的 `client.stream(...)` /
  `client.chat(...)`，以平铺关键字参数传递覆盖项（`model_name=`、
  `subagent_enabled=`），通过构造器配置 agent
  （`DeerFlowClient(agent_name=...)`），FastAPI SSE 示例改为同步生成器，
  "Async streaming" 一节更名为 "Streaming"。公开 API 无变化。([#5843])

- **文档：** 在 harness memory 页面
  （`frontend/src/content/{en,zh}/harness/memory.mdx`）中补上可插拔的
  `MemoryManager` 架构说明；此前该页只讲配置与存储，想接入独立的记忆系
  统只能自行从源码反推契约。新增的 "Memory Manager" 一章解释后端无关的
  契约、通过 `manager_class` / `backend_config` 选择后端、五个内置后端的
  对比，以及 `deermem` 与 `openviking` 各自的接入方式；"Implementing your
  own memory backend" 一章给出最小可运行骨架、可选操作、失败语义
  （`MemoryConflictError` → HTTP 409）与宿主钩子。既有 "Custom storage
  backend" 一节新增提示框，区分替换 DeerMem 的 `storage_class` 与接入完
  全独立的记忆后端。([#5929])

- **文档：** 修正 MemoryManager 指南中照做即会失败的内容（#5929 的勘误，
  中英文同步）。OpenViking 配置按文档写 `failure_policy.read: fail_closed`
  会导致 manager 构建失败——该键只接受 `fail_open` 或 `raise`——且
  `mode: middleware` 是必需项而非推荐项。`from_config` 与 `add`、
  `get_context` 同为必需，跳过它的后端会解析成 `None`。工具模式下还需要
  实现 `get_memory()` 与事实 CRUD 方法，因为除非后端设置
  `requires_passive_writes_in_tool_mode`，否则不会安装
  `MemoryMiddleware`；`create_fact` 返回 `(memory_data, fact_id)`，未知事
  实 id 抛出 `KeyError`（HTTP 404）；`staleness_review_enabled` 默认开启，
  且五个开关都位于 `memory.backend_config` 之下。([#5943])

- **文档：** 为中文 README 补上缺失的「外部聊天消息角色 (External Chat
  Message Roles)」一节，与英文 README 对应章节对齐，置于 Gateway 管理员
  权限等同于代码执行与部署默认值两节之间。内容说明 run 请求与手动线程
  状态更新会以 HTTP 400 拒绝客户端提交的 `system` / `developer` 消息
  （session/PAT 认证不授予 system prompt 权限）；该检查不会重写已有的
  checkpoint——重启不会移除已持久化的指令；以及如何用
  `python backend/tests/poc_external_system_message_injection.py --help`
  在本地验证，包括在一次性线程上运行 `--expect vulnerable` /
  `--expect blocked`。([#6059])

- **文档：** 在智能体指导中加入“扩展优先”评估门槛。`AGENTS.md` 与
  `.github/copilot-instructions.md` 现在要求编码智能体在修改核心代码之前
  先评估能否以打包扩展交付该功能：自包含能力走扩展；核心保留给缺陷修复
  以及 agent 循环、记忆、上下文压缩和鉴权相关的变更；既有贡献点无法表达
  时，为 `extension-api` 增加通用钩子并以扩展实现，而不是把业务逻辑硬编码
  进核心。([#6178])

- **文档：** 让运行事件与扩展示例文档重新与代码一致。
  `backend/docs/RUN_EVENT_STREAM.md` 现在列出目录与契约中早已存在的
  `summarize` 中间件标签并说明 `middleware:summarize` 事件，并新增测试将文档中
  的标签列表固定为 `MIDDLEWARE_EVENT_TAGS`；`backend/docs/summarization.md`
  补充该事件缺失的三个 `changes` 字段。扩展示例不再声称覆盖全部贡献类型：
  它演示八种中的五种，README 为其余类型指向观察者指南和 bookmarks 插件示例。([#6582])
### 内部改进

- **网关：** 删除未使用的代码且行为无变化：前端 `ProxyPolicy` 接口与
  `LANGGRAPH_COMPAT_POLICY` 常量（`frontend/src/core/auth/proxy-policy.ts`）、
  `app/gateway/auth/password.py` 中未使用的 `_CURRENT_VERSION` 密码哈希常量、
  skillscan 编排器中未使用的 `_PYTHON_CLIENT_SINK_METHODS` 集合（其测试现在从
  `_PYTHON_CLIENT_SPECS` 推导 sink 方法），以及 AIO 沙箱远端后端中未使用的
  Lark CLI 配置/数据路径常量——其 `_PROVISIONER_EXTRA_MOUNT_PATHS` 现在复用
  共享的 `_LARK_CLI_RUNTIME_CONTAINER_PATH` 字面量。([#7554])

- **Provisioner：** 从 `docker/provisioner/app.py` 的 `_build_volumes`、
  `_build_volume_mounts` 与 `_build_pod` 中移除被忽略的 `include_legacy_skills`
  参数。请求字段保留在 `CreateSandboxRequest` 上，仍会被接受并记录日志，以便
  旧版网关继续工作，但它不再门控任何挂载——public/custom/legacy 技能投影改为
  无条件构建，精简后的 PVC 测试已在不再传递该标志的情况下断言这一点。([#7555])

- **网关：** 移除未使用的前端组件与一个未使用的辅助函数：没有任何导入引用的
  `components/ai-elements/` canvas-flow 组件集（`canvas`、`checkpoint`、
  `connection`、`context`、`controls`、`edge`、`image`、`node`、`open-in-chat`、
  `panel`、`plan`、`sources`、`toolbar`、`web-preview`），随之移除了
  `@xyflow/react` 与 `tokenlens` 依赖；以及 RAGFlow 社区工具中未使用的
  `_group_searchable_datasets` 函数。无面向用户的行为变化。([#7543])

- **依赖：** 将 `backend/uv.lock` 中传递依赖 `opentelemetry-api` 的锁条目从
  1.41.1 升级到 1.45.1。新版本不再需要 `importlib-metadata`（已连同 `zipp` 一起
  从锁中移除），刷新后的解析还新增了
  `opentelemetry-exporter-http-transport` 与
  `opentelemetry-exporter-otlp-common` 锁条目。([#7510])

- **沙箱：** 让 `test_bench_sandbox_prewarm` 因粗时钟导致的回归变得确定：用固定
  tick 的假时钟替换基准测试模块的时钟绑定（`bench.time`），不再量化真实的
  `time.monotonic` 并空转等待新桶开始。`Trace` 现在从受控时钟初始化，asyncio
  保留真实时钟使超时仍会触发，tick 恰好在 acquire/工具事件门控处推进；原先针对
  同一 tick 的用例变为对 0.0 与 0.015 tick 偏移参数化的用例，
  `backend/tests/AGENTS.md` 记录了该模式。([#7513])

- **依赖：** 将前端锁文件中的 `zod` 从 4.3.6 升级到 4.6.7。该依赖是间接依赖，
  因此只有 `frontend/pnpm-lock.yaml` 发生变化。([#7512])

- **依赖：** 将后端锁文件中的 `langgraph-checkpoint-postgres` 从 3.1.2 升级到
  3.1.3。([#7511])

- **网关：** 对钉钉 stream 消息处理器任务保持强引用，并记录其失败。此前 stream
  循环用裸 `asyncio.create_task(...)` 把每一帧交给
  `client.background_task(...)`，结果被直接丢弃；asyncio 在任务被 await 之前只
  持有弱引用，处理器可能在执行中途被垃圾回收并静默丢弃一条消息，其抛出的异常
  也永远不会被观察到。任务现在进入
  `DingTalkChannel._background_tasks`，由 done 回调将其移出（集合保持有界），
  `_log_task_error` 负责取出并记录异常，与子智能体执行器和 MCP 会话池使用的
  跟踪方式一致。([#7429])

- **脚本：** 用新的测试套件固定 `scripts/test-config-version.sh` 包装脚本的 uv
  索引隔离。该包装脚本的存在意义是：主机上的 `uv` 指向屏蔽依赖的镜像时仍能运行
  `tests/test_config_version.py`，但此前没有任何东西固定这一契约：漏清
  `UV_INDEX`/`UV_EXTRA_INDEX_URL`/`UV_INDEX_URL` 中的任一名称，或漏掉
  `UV_DEFAULT_INDEX` 导出，都会悄悄恢复该包装脚本当初要解决的失败。新增的
  `test_test_config_version_script.py` 在 `PATH` 上用替身 `uv` 运行真实脚本，
  断言子进程实际收到的环境，并断言 `--deselect` 等参数会转发给
  `pytest -q tests/test_config_version.py` 调用。([#7453])

- **MCP：** 新增测试覆盖，表明其他事件循环上的等待者在刷新属主失败后会重试令牌
  刷新——无论属主死于取消还是 `RuntimeError`。新的 `OAuthTokenManager` 用例先
  挂起对令牌端点的首次 `post`，再让一个由独立 `asyncio.run` 调用方组成的
  `ThreadPoolExecutor` 并发发起，断言某个待决等待者会选出替代属主，且所有等待者
  都带着刷新后的令牌恢复。动态上下文的 blocking-IO 测试现在把
  `_read_failures_are_fatal` 补丁为 false，并在 `finally` 块中释放被阻塞的
  inject，使场景在断言失败时也能清理。([#7458])

- **依赖：** 将 `tests/skills/requirements.txt` 中的 `pillow` 从 12.3.0 升级到
  13.0.0。([#7443])

- **依赖：** 将前端的 `happy-dom` 从 20.11.1 升级到 21.0.4，并把装饰性的
  `FlipDisplay` 动画与 DOM 测试套件隔离。Happy DOM 21 的动画取消会 reject
  `finished`，因此 `subtask-card` 与 `tool-call-details` 的内容/状态套件
  现在换用 `tests/unit/helpers/flip-display.tsx` 替身，它通过 `uniqueKey` 保留
  子元素、类名与键控重挂载，而不触发 Motion 的浏览器动画生命周期；真实动画行为
  仍留在 Playwright，rejection 上报保持启用。([#7391])

- **lark：** 通过回归测试与文档固定 Lark CLI 下载中 `_publish_bytes_atomically` 的
  失败契约。写入、fsync 或 `os.replace` 失败时原文件保持完好；移除暂存临时文件是
  尽力而为的：即使 unlink 失败，甚至告警日志处理器本身抛出异常，最终抛出的仍是
  原始发布错误（包括 `KeyboardInterrupt`）。测试还记录了 `mkstemp` 以 `0o600` 模式
  发布、随后由调用方对最终路径执行 chmod。清理调用本身已在 #7200 中落地；本次变更
  将其锁定以防回归。([#7329])

- **依赖：** 在 `frontend/package.json` 与 lockfile 中将 `next` 从 16.3.8 升级到
  16.4.1。([#7384])

- **技能：** 在技能审查 CI 中独立于技能包审查运行根级公共技能脚本回归套件
  （`tests/skills/`）。新增的 `skill-tests` job 会同步 backend dev 依赖组并对
  `tests/skills` 运行 `pytest`，在缺少 `duckdb`、`openpyxl` 或 `requests` 时改为
  失败而不是静默跳过数据分析测试，并设置 `PYTHONDONTWRITEBYTECODE=1`，使测试导入
  不会在被审查的技能包里留下 `.pyc` 文件。对 `tests/skills/**` 的修改现在会触发
  该 workflow；新的 `test_skill_script_ci.py` 固定该 job 会持续收集每个根级技能
  测试模块，并继续受与技能包审查相同的 draft 过滤器约束。([#7350])

- **配置：** 新增 `make test-config-version` 目标，针对公共 PyPI 运行配置升级套件
  （`tests/test_config_version.py`）。此前在 `uv` 所指镜像会屏蔽依赖的主机上，该
  套件会失败，且没有不动运维索引的解决办法；`scripts/test-config-version.sh` 会
  取消设置 `UV_INDEX`、`UV_EXTRA_INDEX_URL` 和已弃用的 `UV_INDEX_URL`，导出
  `UV_DEFAULT_INDEX=https://pypi.org/simple`，并运行
  `uv run --locked pytest -q tests/test_config_version.py`，额外参数原样转发。
  常规 `uv` 与 `config-upgrade` 调用仍保留主机配置的索引，`CONTRIBUTING.md` 已
  记录这个可选启用的目标。([#7251])

- **依赖：** 在 backend lockfile 中将 `oauthlib` 从 3.3.1 升级到 4.0.0。该依赖是
  间接依赖，因此只有 `backend/uv.lock` 发生变更。([#7240])

- **依赖：** 在 backend lockfile 中将 `certifi` 从 2026.4.22 升级到 2026.10.19，
  刷新其随包分发的 CA 证书列表。([#7239])

- **依赖：** 在 backend lockfile 中将 `pillow` 从 12.3.0 升级到 13.0.0。该依赖是
  间接依赖，因此只有 `backend/uv.lock` 发生变更。([#7238])

- **前端：** 移除已弃用且未使用的 `hast` 和 `@types/gsap` 包。现有 `@types/hast`
  与 GSAP 自带类型继续提供所需声明。([#7108])

- **测试：** Windows 上跳过仅适用于 POSIX 的技能变更用例，保留可移植覆盖，并在
  数据库删除测试前释放 fixture 的池化 SQLite 连接。([#7154])

- **基准测试：** 为独立沙箱基准新增可选的 OpenSandbox 覆盖，通过生产提供方测试
  冷/暖复用、副本压力与空闲回收。清理失败会产生关闭失败证据，不再生成成功的基准
  汇总。([#7059])

- **测试：** 将允许列表中的 Windows 基础系统与临时目录环境变量传给隔离的
  live-policy pytest 子进程，让解释器可以初始化，同时保留凭据隔离。([#6439])

- **测试：** 修复 Windows 宿主上命令执行、二进制读取、Lark 文件模式、技能审查和
  扩展归档检查中的六处 fixture 与断言失败，保留原有行为契约。([#6787])

- **CI：** 相关示例、宿主代码、依赖、检查器或工作流变更时，对每个内置示例运行统一
  扩展打包检查，验证真实 wheel 与浏览器资源。([#6788])

- **MCP：** 暴露按服务器划分的发现结果，包含完整包装的工具组与 stdio 绑定所有权。
  保留现有有序扁平化公共 API，并区分成功但零工具的发现与失败，为选择性缓存提供
  前置能力。([#6734])

- **deps：** 升级 `/backend` 中的 `lark-oapi`：1.5.5 -> 1.7.3。([#6665])

- **模型：** 让推理内容捕获只有一个归属。`patched_mimo` 和 `patched_stepfun` 两个
  OpenAI 兼容适配器中字节级相同的私有副本 `_with_reasoning_content` 和
  `_get_typed_choice_message` 移到 `models/reasoning_capture.py`
  （`with_reasoning_content`、`typed_choice_message`），对“附加而不改动”语义的修复
  不会再落进一个适配器而漏掉另一个；推理处理确实不同的提供方保留自己的代码，任何
  模块若复述这两个函数体，源码普查测试都会失败。([#6639])

- **社区工具：** 让检索凭据处理只有一个归属。`community/lightrag` 和
  `community/ragflow` 中字节级相同的 `SecretStr` 解包、API 密钥脱敏和拒绝 URL
  userinfo 的副本移到 `community/provider_credentials.py`（`resolve_api_key`、
  `redact_secret`、`reject_url_userinfo`），加固一个提供方不会再让另一个无声地保持
  未修复状态；提供方各自的策略（LightRAG 容忍缺失密钥、RAGFlow 拒绝密钥）仍由各
  提供方保留，任何提供方包若复述这些规则，普查测试都会失败。([#6638])

- **测试：** 把四个用裸 `Path.symlink_to` 植入 fixture 符号链接的后端测试改走现有的
  `symlink_or_skip` 辅助函数，未开启开发者模式的原版 Windows 主机会跳过它们，而不再
  报 `OSError: [WinError 1314]`。TOCTOU 沙箱权限测试在安装其 `os.lstat` 钩子之前会
  探测符号链接创建能力，并标记为仅 POSIX。运行时代码无改动。([#6619])

- **support-bundle：** 启动器的 dotenv 测试现在能在 Windows 主机上通过。
  `backend/tests/test_support_bundle.py` 的全部 30 个失败都汇于
  `_local_launcher_home()`：`shutil.which("bash")` 解析到 System32 里的 WSL
  启动器（套件中仅剩的一处 `shutil.which("bash")`——#5404 的
  `require_script_bash()` 桩已迁移了其它所有文件，且该桩的 UTF-16 输出破坏了
  子进程解码）；即使是真的 Git Bash，返回的也是测试无法转回 Windows 目录的
  MSYS 路径。该辅助函数现在改用 `require_script_bash()`，在 shell 脚本内部用
  `cygpath -w` 转换 home 目录（经由 argv 传递可让 MSYS 重写字面量
  `'${PWD}'` 的场景），并为不带引号的 `~/...` fixture 固定 `USERPROFILE`——
  Git Bash 与 Python 的 `expanduser()` 从不同的变量解析它。POSIX 主机不受
  影响。([#6544])

- **deps：** 升级 `/backend` 中的 `mako`：1.3.12 -> 1.4.2。([#6524])

- **deps：** 升级 `/frontend` 中的 `next`：16.3.6 -> 16.3.8。([#6523])

- **deps：** 升级 `/backend` 中的 `langgraph-sdk`：0.4.2 -> 0.4.4。([#6514])

- **测试：** 从两个后端测试中移除 Windows 时钟与路径假设。此前
  `test_dotenv_location_tilde_expands_like_source[quoted-config-path]` 断言 POSIX
  路径写法，现在使用平台原生的 `str(Path(...))` 值；
  `test_scheduled_cleanup_barrier_keeps_lease_renewal_and_remote_cancel_active` 用
  严格的 `>` 比较两个紧邻的 UTC 时间戳，Windows 的粗粒度时钟可能使二者相等，现在
  改为在 30 秒租约窗口内提前 10 秒建立已确认的截止期限。([#6474])

- **blocking-io：** 阻塞 I/O 检测器输出的路径现在以可移植方式比较。JSON
  schema 测试此前用 `str(source_file)` 断言输出的 `location.path`，但
  `scan_file` 通过 `relative_to_repo` 构造该字段，两个分支都返回
  `.as_posix()`——在 Windows 上 `str()` 产生反斜杠，测试因此在 Windows 上
  失败，而跑在 Linux 上的 CI 看不到这一失败。断言现在改用
  `source_file.as_posix()`；在 Linux 上是无操作，检测器、其输出 schema 和
  其余测试均不变。([#6427])

- **deps：** 升级 `/backend` 中的 `urllib3`：2.7.0 -> 2.8.0。([#6404])

- **deps：** 升级 `/backend` 中的 `pyjwt`：2.13.0 -> 2.15.0。([#6403])

- **deps：** 升级 `/frontend` 中的 `next`：16.3.3 -> 16.3.6。([#6402])

- **测试：** 在 Windows 上跳过超出 MAX_PATH 的 blocking-io 锚点。
  `backend/tests/blocking_io/` 下的十二个锚点此前必然失败，报
  `OSError: [Errno 206] Filename or extension too long`：它们在磁盘上演练的文档
  布局（`users/<uid>/projects/<hash>/documents/<xx>/<sha256>/<id>/original`）在
  pytest `tmp_path` 前缀下会超出 Windows 的 260 字符限制。三个受影响文件统一
  应用模块级 `pytest.mark.skipif(os.name == "nt", ...)` 标记，与已合入的主机
  限定锚点约定一致；锚点在 POSIX 上照常运行，这些标记在那里是空操作。不改动
  生产代码。([#6361])

- **测试：** 为 run-change 时钟修复及其回滚补充历史回归覆盖。从已
  发布的迁移图谱在 `0023_user_preferences` 或
  `0024_project_documents` 处创建的数据库会跳过后插入的
  `0023_run_change_seq` 祖先节点；新增测试重建了这两张受影响的图
  谱，针对真实的启动 bootstrap、遗留行与线程删除预留/状态写入做演
  练，并验证健康位置能在反复 bootstrap、降级与再升级后保持不变。仅
  文档性质——修复本身已在 #5517 落地；无运行时行为变化。([#5518])

- **重构：** 能力画廊与 MCP 连接校验的内部清理：
  具名的状态/操作辅助函数配合提前返回，拆出独立的
  `validate_mcp_connection()`（422 响应不变），共享
  `installationQuery()`，并从 `catalogForServer()` 移除未使用的
  display-name 参数。渲染出的 UI 与行为均无变化。([#5580])

- **依赖：** 将 `/backend` 中的 `anyio` 从 4.13.0 升级到 4.14.2。
  ([#5583])

- **测试：** 新增由各沙箱 provider 共享的离线搜索契约测试。新的
  112 用例参数化套件针对共享的 fixture 文件系统，
  通过全部六个适配器执行相同的 `ls` / `glob` / `grep` 场景，
  覆盖被忽略的后代、特殊路径、grep 范围、溢出、
  传输失败与不可用的二进制。生产代码未变。([#5677])

- **依赖：** `langgraph-checkpoint` 升级到 `>=4.2.0,<5.0`，
  postgres extra 的 `langgraph-checkpoint-postgres` 升级到
  `>=3.1.2,<3.2`，使 `checkpoint_patches.py` 得以移除其
  `InMemorySaver` 补丁，改用上游对“完整 → 增量迁移后首次写入被丢
  弃”与普通值增量种子检测的修复。这些下限是关键的：缺少它们时，解
  析器可能悄悄装上已不再打补丁的问题版本。行为不变——本地补丁此前只
  是在掩盖该 bug。([#5734])

- **测试：** 覆盖增量历史缓存的 full→delta 迁移，并钉住两个仍未修复
  的上游 `DeltaChannel` 缺陷。迁移契约现在会在历史缓存关闭、冷启动
  与热缓存三种状态下运行，断言物化后的历史与未缓存 saver 摘要一致；
  新增回归用例钉住 langgraph#8382（同一 superstep 的并行写入重放时
  脱离实际顺序）与 langgraph#8448（Postgres 分页增量遍历会污染游标，
  导致较旧的 checkpoint 水合为空），在上游修复落地前标记 skip。
  无运行时行为变化。([#5797])

- **tests：** 让 blocking-I/O 的 Lark auth-complete 测试在 Windows 上可用。
  此前 CLI 夹具是一个无扩展名的 POSIX shell 脚本，Windows 上的生产 CLI 发
  现机制无法解析它，测试还没跑到要覆盖的子进程逻辑就因 HTTP 404
  （`lark-cli is not installed`）失败。现在 Windows 上生成 `.cmd` 桩
  （POSIX 仍为可执行 shell 脚本），放在含空格的目录中并经生产 PATH 查找
  解析；植入假的应用凭据让授权完成流程真正到达 CLI，并断言认证成功及返
  回的用户名。夹具约定已补充到 `backend/tests/AGENTS.md`。([#5826])

- **tests：** Windows 开发机上跳过 22 个绑定 POSIX 宿主环境的后端测试，而
  不是让它们硬性失败。`test_extension_dependency_sync.py` 的 11 个用例直
  接调用 `make -n`（GNU make 不在文档化的 Windows 安装范围内，报
  `FileNotFoundError`），`test_lark_broker.py` 的 10 个用例直接执行
  `#!` 脚本（`WinError 193`），还有一个 boxlite shim 测试在 `os.chmod` 后
  断言 POSIX 的执行位语义。全部采用条件跳过：PATH 上有 `make` 的
  Windows 仍会运行 Makefile 契约测试，纯逻辑测试处处运行，Linux/CI 覆盖
  不变。([#5931])

- **tests：** `tests/test_file_signature.py` 的夹具改为按字节写入，避免
  Windows 文本模式的换行转换混入。三个测试用 `Path.write_text(...)` 构造
  夹具却断言字节级一致；Windows 上换行落盘为 CRLF，而
  `read_config_with_signature()` 的契约就是原样返回磁盘上的字节，返回值
  正确，测试却失败（10 例中 3 例）。夹具现在改用 `write_bytes(...)`，stat
  过期测试改为二进制追加；产品行为无变化。([#6042])

- **网关：** agents、subagents 与 managed-models 路由的持久写入现在共用一个
  `run_drained_write` 辅助函数，在客户端断开后先排空写入再传播取消，取代
  三份各自为政的路由内实现；托管子代理与托管模型的保存现在只按异常类型
  记录意外失败日志。端点的取消与错误契约保持不变。([#6151])

- **gateway：** 内存变更路由（清空、事实的创建/更新/删除、导入）现在改用其他
  持久化写入共用的 drained-write 辅助函数，移除该 router 私有的包装。线程外
  执行与取消排空语义不变；意外失败会额外留下一条仅含异常类型的丢失写入
  日志。([#6164])

- **tests：** 修复四个在 Windows 开发机上必然失败的后端测试，全部源于测试侧
  的平台假设：skill-review 的耗时断言改用 `time.perf_counter()`（Windows 上
  `monotonic` 约 15.6 ms 的时钟粒度会把线性扫描测成 0.0），personal MCP 的
  owner-only 权限位检查在 `chmod` 无法表达时跳过，project-shelf 的最近优先
  测试固定严格递增的 `updated_at`，不再依赖时钟粒度。无生产代码变更。([#6167])

- **护栏：** TypeSafe 风险闸门评估脚本
  （`backend/scripts/eval_typesafe_risk_gate.py`）支持自定义评分标准并记录
  实际评估的策略。新增 `--instructions`、`--criteria-true`、
  `--criteria-false` 参数透传 provider 的评分标准覆盖，使阈值、
  `max_state_chars` 与评分标准可在同一循环中校准；JSON 报告新增 `policy`
  对象，记录生效的指令与两项标准——自定义标准的运行不再与默认策略运行
  无法区分。provider 内置文本成为公开常量（`DEFAULT_INSTRUCTIONS`、
  `DEFAULT_CRITERIA_TRUE`、`DEFAULT_CRITERIA_FALSE`）；护栏运行时行为
  不变。([#6179])

- **测试：** LangGraph Studio 路由测试在 Windows 上改为优雅停止开发服务器。
  那里 `terminate()` 等价于 `TerminateProcess`，服务器不会执行任何关闭钩子，
  开发持久化的 flush 无法落盘——测试所演练的重启后状态因此丢失。fixture
  现在向子进程组发送 `CTRL_BREAK_EVENT`（uvicorn 按 SIGBREAK 处理），优雅
  停止超过十秒时再退回强制杀死。POSIX 行为不变。([#6197])

- **配置：** `deerflow/config` 中 14 处布尔值拒绝校验收敛为一个共享助手；此前以不带字段名
  的消息拒绝布尔的数值字段现在会指出字段名，例如
  `pool_size must be an integer, not a boolean`。([#6226])

- **测试：** 阻塞 I/O 的 Web 工具 URL 校验回归测试不再依赖平台相关的数字
  主机解析或外部 DNS。原来的 `http://127.1/` 探针依赖各操作系统解析器把
  这种简写展开成回环地址；现在改为合成一个 `.invalid` 主机名，通过在真实
  `socket.getaddrinfo` 包装之下 patch `_socket.getaddrinfo` 的夹具解析到
  回环地址，并断言每条工具路径都真正到达了该夹具。不支持地址族时会失败，
  而不是得到伪造的 IPv4 应答；在事件循环上解析仍会被严格门禁判为失败。
  ([#6314])

- **测试：** `cd backend && make test` 现在把离线测试套件按时长均衡拆成四个
  分片并行运行，任一分片失败即整体失败，取代原先的单进程串行执行。
  `TEST_JOBS`（默认 4）控制分片数，`TEST_JOBS=1` 可顺序运行同样的分片；
  `make test-shard` 与 CI 的分片方式不变，live 与阻塞 I/O 测试仍被排除。
  新增测试用离线 worker 替身固定了分片并行启动与“等待全部分片再报失败”
  的行为。([#6324])

- **集成：** Lark/Feishu CLI 的输出改为按 UTF-8 解码，不再使用宿主 locale。
  `lark-cli`（通过 `@larksuite/cli` npm 包分发的原生二进制）与 npm 都会向管道
  写入 UTF-8，但 `lark_cli.py` 中的每一处捕获都只传了 `text=True` 而未指定
  `encoding`，因此在 ANSI 代码页非 UTF-8 的宿主上（cp936、cp1252）非 ASCII
  字段会被静默破坏——`auth status --json` 返回的 `userName` 变成乱码，而无法
  解码的字节还可能让读取线程异常退出、使 `stdout` 变成 `None`，从而把一个正常
  的 CLI 报告为不可用。([#6590])

## [2.1.0] — 2026-09-24

本节累积面向 [2.1.0](https://github.com/bytedance/deer-flow/milestone/2)）的工作。
该里程碑随本次发布收尾，共合并 **772 个 pull request**。

### ⚠ 不兼容变更（Breaking Changes）

- **网关：** 现在会无条件签发请求 trace id，且每个 Gateway HTTP 响应都会携带
  `X-Trace-Id` header。此前二者均受 `logging.enhance.enabled` 控制；该配置现在
  **仅控制日志输出**——即日志记录是否包含 `trace_id` 字段及其格式。此 header
  无法关闭；使用默认 `enabled: false` 的安装在升级后也会开始收到它。定时任务、
  MCP 任务通知 run、IM 渠道消息以及内嵌 `DeerFlowClient` 都会为每个工作单元绑定
  一个 id，因此此前没有 trace id 的 run 记录、checkpoint 元数据和 Langfuse trace
  现在也会包含它。run 请求的 `metadata` 或 `config.context` 中提供的
  `deerflow_trace_id` 现在会被忽略并覆盖，以确保响应 header、日志和持久化 run
  保持一致；如需跨服务固定关联 id，请发送 `X-Trace-Id` 请求 header。`logging`
  仍需重启后生效。未新增或移除任何配置键。([#5119])
- **技能：** 沙箱现在将 `/mnt/skills` 保留给“仅启用项”的托管投影视图。
  `DEER_FLOW_HOST_SKILLS_PATH` 与 `SKILLS_HOST_PATH` 不再使用；Docker/AIO 和
  hostPath 部署会从 `DEER_FLOW_HOST_BASE_DIR` 推导投影路径。指向 `/mnt/skills`
  或其子路径的 E2B operator 挂载会被跳过并告警，避免遮蔽托管投影；请将额外内容
  挂载到其他容器路径。用户投影会从磁盘重读全局启用状态，使切换在下一次获取沙箱时
  跨 Gateway worker 生效。既有 E2B 沙箱在重建前仍保留创建时快照；PVC 模式暂不提供
  已禁用技能的文件系统隔离。([#4178])
- **沙箱：** E2B 现在将 `sandbox.replicas` 作为进程级容量上限来强制执行。默认的
  `wait` 策略会等待 `acquire_timeout`，随后令当前智能体回合失败。DeerFlow 不会自
  动重试该回合。可使用 `burst` 配合 `burst_limit` 允许有限地超出额度多开 VM。`reject`
  策略可在返回容量错误前先回收一个预热 VM。([#4391])
- **技能：** 包含 `SKILL.md` 的目录现在是一个运行时包边界。该包内嵌套的 `SKILL.md`
  文件被视为支撑数据，不再注册为独立技能；若自定义目录结构较为特殊，需将可独立加
  载的技能移到不带自身 `SKILL.md` 的命名空间目录下。([#4098])
- **记忆：** 记忆系统现已可插拔（`memory.manager_class` 选择后端；默认 `deermem`
  自包含）。DeerMem 私有配置从 `memory:` 顶层移入 `memory.backend_config`，`/memory/config`
  响应（以及 `client.get_memory_config()`）的结构也发生了变化。([#4122])
- **记忆：** `/memory/config` 与 `client.get_memory_config()` 不再返回扁平的 DeerMem
  字段（`storage_path`、`max_facts`、`debounce_seconds`、`token_counting`、`guaranteed_*`
  、`staleness_*` 等）。改为返回 `{enabled, mode, injection_enabled, manager_class,
  backend_config}`，其中 `backend_config` 是一个由当前后端自行解释的不透明 dict
  。记忆*数据*响应（`/memory`、`/memory/status` 的 data）未变。读取旧扁平字段的
  外部 API / SDK 客户端需改为读取 `backend_config`。([#4122])
- **记忆：** 自定义 `memory.storage_class` 发生迁移：旧的默认路径 `deerflow.agents.memory.storage.FileMemoryStorage`
  已不存在（现为 `deerflow.agents.memory.backends.deermem.deermem.core.storage.FileMemoryStorage`
  ）。自定义 `MemoryStorage` 子类的 `__init__` 必须接受 `config`（此前为无参）。
  损坏或过期的 `storage_class` 会记录错误并回退到 `FileMemoryStorage`（不会崩溃
  ）——请更新路径与签名以恢复使用。([#4122])
- **记忆：** `storage_path` 的语义由“文件路径”改为“根目录”。抽象化之前，绝对 `storage_path`
  是共享的记忆文件（不按用户隔离），相对值则是 data base_dir 下的全局文件。现在
  `storage_path`（无论绝对或相对）都是根目录；按用户的记忆存放在 `{storage_path}/users/{uid}/memory.json`
  。若升级后仍保留旧的默认 `storage_path: memory.json`（一个相对文件名），会导致
  按用户的记忆孤立，或在保存时触发 `NotADirectoryError`。因此旧版迁移会**带告警
  丢弃以 `.json` 结尾的文件式 `storage_path` 值**，且当 `storage_path` 解析到一
  个已存在的文件时工厂会**抛出异常**。如需自定义根目录，请将 `memory.backend_config.storage_path`
  设置为一个目录。([#4122])
- **记忆：** 当 `memory.mode: tool` 搭配一个未实现 `search()` 的后端时，现在会在
  Gateway 启动时由 `MemoryManager` 的不变量校验快速失败并抛出 `ValueError`，而不
  是启动成功后在每次 `memory_search` 调用时静默返回空结果。两个内置后端都实现了
  `search()`（DeerMem 会检索，`noop` 返回 `[]`），因此仅影响未覆盖 `search()` 就
  接入的自定义后端。这是有意为之——静默返回空比启动期报错更糟。修复方式：切换到 `mode:
  middleware`，或覆盖 `search()`（并设置 `supports_search=True`）。([#4324])

- **配置：** `database.checkpoint_delta_snapshot_frequency` 已迁移为
  `database.checkpoint_delta.snapshot_frequency`，默认值从 `1000` 改为 `10`。
  旧顶层字段仍会在告警后映射到新字段，显式的新字段优先。依赖旧默认值的 delta
  模式部署现在会将快照频率提高 100 倍；如需保留原节奏，请显式设置为 `1000`。([#4516])
- **Docker：** 两份 compose 文件发布的入口端口现在默认只绑定回环地址
  (`127.0.0.1`)。依赖旧 `0.0.0.0` 绑定的部署必须设置 `BIND_HOST` 才能向其他网卡
  暴露服务。([#4618])

### 新增

#### 调度器
- **scheduler：** 定时任务在 `once` 和 `cron` 之外新增 `interval`
  （`schedule_spec.every_seconds`）。节奏为 UTC 的 `now + N`，
  不补跑错过的节拍。N 不小于 `scheduler.min_once_delay_seconds`
  （默认 60 秒），不大于 30 天。([#5291])

- **scheduled-tasks：** 保存任务前即可查看即将到来的 cron 触发时刻。
  `POST /api/scheduled-tasks/preview-cron` 接受五段式 cron 表达式、时区、1–10
  的 `count`（默认 5）与一个可选的带时区（aware）参考时间，返回规范化后的
  cron、生效的 UTC 参考时间，以及 UTC 与本地时间下的触发时刻。
  它在工作线程中运行调度器自己的计算器，因此 DST 处理与保存后的任务实际
  行为一致；它不预留任何资源，也不触碰任何 task、thread 或 run 存储；输入
  非法与日期范围失败都会返回 422。([#5381])

- **scheduled-tasks：** 可以在服务端按触发状态过滤 run 历史。过去要找一个罕见
  的失败，只能把每一页历史都下载下来在客户端过滤，因为埋在大量较新成功记录
  后面的失败可能出现在任何一页；`GET /api/scheduled-tasks/{task_id}/runs`
  现在接受 `?status=`，取值有 `queued`、`launching`、`running`、`success`、
  `failed`、`skipped` 与 `interrupted`，并在分页之前应用该谓词，因此
  `?status=failed&limit=50&offset=0` 返回的就是第一页真正的失败记录。未知
  取值（包括父任务自身的 `completed`）返回 422，空结果返回 `[]`，
  未过滤时的数组响应保持不变。([#5384])

- **scheduled-tasks：** 定时任务详情面板可以向后翻页浏览执行记录。此前它只显示
  最新 50 条，尽管端点早已支持 limit 与 offset，更早的记录在 UI 上无法访问。
  “较新记录”、“更早记录”与“最新记录”导航现在会在历史中翻页，
  并带有本地化的页面、加载、错误与重试状态；每次请求都会多取一行来判断
  是否存在更早的页面，而不是凭空编造一个总数；最后一页不满时会禁用“更早
  记录”，切换任务会重置到最新页并取消过期的请求，使迟到的结果不会替换新
  任务的历史；且只有最新页会轮询。([#5363])

#### 认证
- **认证：** 新增用于程序化 API 访问的个人访问令牌（PAT）：
  `POST/GET/DELETE /api/v1/auth/pats` 用于管理令牌（仅展示一次，以 SHA-256
  摘要存储）；默认拒绝的路由策略只允许会话/run 生命周期路由，并进一步受令牌的
  `threads`/`runs` scope 限制；任何具有取消能力的请求维度（`?action=`、
  `multitask_strategy`）还额外要求 `runs:cancel`。([#5041])
- **认证：** 登录限流参数可配置：`auth.local.max_login_attempts`（默认 5，最小 2）
  与 `auth.local.lockout_seconds`（默认 300），实时解析，配置重载后下次登录即生效
  ，无需重启 Gateway——这对多名用户共享同一出口 IP 的企业代理 / NAT 部署是解锁
  通道。默认值不变。([#5110])

- **settings：**账户偏好可以跨浏览器清理或设备更换保留。通知开关、默认模型、对
  话模式与推理力度以独立的 `(user_id, key)` 行存储，位于需会话认证的
   `GET`/`PATCH /api/v1/auth/preferences` 之后，并在首帧渲染前从服务端拉取，同
  时配备标签页本地的发件箱与有上限的退避重试，因此失败的写入不会被静默丢弃；
  `null` 会重置某个字段。只有这四个白名单字段会被传输——设备通知权限、显示设置
  与线程级模型覆盖都保留在本地，自动的输入框回退也不会作为显式账户偏好上传。现
  有的无作用域本地设置不会被迁移，因为它们没有已知归属，因此用户升级后需要重新
  选择这四项。([#5397])

#### 智能体与运行时
- **scheduler：**定时任务可以把 `assistant_id` 固定为 `lead_agent`（默认）或创
  建者已有的自定义智能体。未知或格式错误的名称返回 422。工作区的创建/编辑表单
  提供同样的选择。([#5286], [#5288])

- **gateway：**`GET /api/threads/{thread_id}/runs/page` 以
   `(created_at, run_id)` 键集游标翻页遍历线程 run 历史（
  `{data, has_more, next_before_created_at, next_before_run_id}`）。
  `GET /api/threads/{thread_id}/runs` 仍返回仅含最新 100 条 run 的裸数组，以便
   LangGraph SDK 客户端继续工作。([#5282], [#5283])

- **中间件：** 新增 `TokenBudgetMiddleware`，强制单个 run 的 token 预算，在主智
  能体与子智能体之间累加共享。([#3412])
- **中间件：** 结构化的工具结果元数据与工具进度状态机，让运行时对多步工具流拥有
  一等可见性。([#3601])
- **上下文：** 每个 run 记录生效的记忆身份，并在摘要过程中持久化持久上下文（系统
  消息、记忆与工具状态），以结构化运行时元数据的形式发出，压缩（compaction）不再
  丢失这些信息。([#3556]、[#3887]、[#3906])
- **运行时：** 目标延续（goal continuation）允许 run 跨多个智能体回合朝目标继续
  执行，并跟踪、限制 `continuation_count`。([#3858])
- **子智能体：** 系统维护的委派账本（delegation ledger）防止对在途任务重复委派，
  并设总委派上限以约束单个 run 的扇出。([#3877]、[#4115])
- **子智能体：** 在会话中持久化并展示子智能体的步骤历史。([#3845])
- **工具：** 结构化摘要取代预览中原始的超大工具输出。([#3377])
- **文件：** 文件工具引入确定性的“写前读”版本门控，避免覆盖并发编辑。([#3912])
- **网关：** 感知缓存的成本核算将 token 成本归因到缓存 / 未缓存路径；Redis stream
  桥接启用分布式事件流；并向用户暴露手动上下文压缩。([#3920]、[#3191]、[#3969])
- **网关：** 可通过 `stream_bridge.heartbeat_interval_seconds` 配置 stream bridge
  的心跳间隔（默认 15 秒），使位于激进 proxy 空闲超时之后的部署可以统一调节 SSE、
  `/wait` 和内部订阅者。([#5017])
- **运行时：** 双模式 checkpoint 存储（基于 LangGraph `DeltaChannel`）将长调研 /
  编码 run 的会话存储从 O(N²) 降至近线性。([#4292])
- **智能体：** 配置声明的主智能体中间件，让部署方无需修改运行时链即可加入自定义
  `AgentMiddleware` 类。([#3964])
- **智能体：** 按智能体的模型与生成设置（`temperature`、`max_tokens`、`thinking_enabled`
  、`reasoning_effort`）可覆盖共享的模型 profile。([#4347])
- **运行时：** 记录终态的 artifact 投递回执，使预期要 `present_files` 的 run 在
  投递失败时不再误报成功。([#4365])
- **上传：** 通过 `list_uploaded_files` 工具懒加载历史文件，而非注入完整清单。([#4174])

- **运行时：** Delta 模式 checkpoint 历史缓存（内存/Redis）支持 O(1) 增量合成，
  通过 `database.checkpoint_cache` 配置。([#4638])
- **调度器：** `scheduler.recursion_limit` 可设置定时运行的 LangGraph super-step
  上限（默认 1000，与 Web UI 一致，并受 `max_recursion_limit` 限制）。([#4848])
- **运行时：** 每次工具调用都会携带由运行时签发且可防篡改的工具回执；有界回执账本
  会注入模型上下文，使智能体能在报告中引用执行证据。默认通过新的 `verification`
  配置节启用。([#4659])
- **子智能体：** 子智能体委派现在可验证，并按 RFC #4651 分层实现：每份子智能体
  报告都必须引用工具回执（例如 `[r3 write_file]`），并为每个交付物附上可验证
  handle；主智能体会将这些引用与子智能体的实际执行记录交叉核对，`task` 委派的
  `acceptance_criteria` 也会在父侧确定性检查（文件是否存在/非空、记录的测试命令
  退出状态），无法判定的项目会报告为 UNVERIFIED，而不是静默通过。([#5076]、
  [#5090]、[#5109])
- **澄清：** 人工输入卡片支持结构化表单字段，智能体可精确请求所需信息。([#4406])
- **子智能体：** 内置子智能体会接收当前日期上下文锚点，使相对日期任务与主智能体
  直接处理时表现一致。([#4797])
- **子智能体：** 设置页新增部署级子智能体目录；自定义智能体可配置显式 worker
  allowlist，并在 prompt 与执行阶段同时强制执行。([#4887])
- **子智能体：** 并发由统一的进程级容量控制器管理；可选 `batch_task` 工具可把大量
  独立项目作为基于 SQL 的持久、可恢复批次执行，支持租约、有限重试、暂停、恢复与
  取消，并在聊天中展示进度。([#4998])
- **智能体：** 注入 lead / 子智能体 prompt 的当前日期上下文遵循可选的
  `DEER_FLOW_DATE_TIMEZONE` 环境变量（IANA 名称，如 `Asia/Shanghai`），非 UTC
  部署的用户在午夜前后不再被告知错误的“今天”；未设置时保持服务器本地时区行为。
  ([#5154])
- **子智能体：** 被委派的子智能体可以发现此前回合上传的文件：父 run 经校验的
  `uploaded_files` 边界会注入子智能体的图状态，使 `list_uploaded_files` 可参与
  正常的工具策略过滤（持久 `batch_task` worker 保持禁用）。([#5170])

- **agents：**读取先于写入的拦截现在会把被阻止的 `write_file` / `str_replace`
  调用中无用的负载（`content`、`old_str`、`new_str`）从发往模型的请求中剔除。
  被阻止的调用从未执行，必须在重新读取后重新发出，因此原始参数只会占用上下文；
  已存储的历史、回执与 run 日志都会保留它们。被阻止的结果会与调用出现位置配对
  （工具调用 id 可能跨回合重复），而历史被重写的请求会丢弃 OpenAI 的 `resp_`
  响应 id，使 `use_previous_response_id` 链无法恢复原始的服务端历史。由
   `read_before_write.elide_blocked_payloads`（默认开启）与
   `read_before_write.elide_min_chars`（默认 2000）控制。([#5329])

- **agents：**`ToolOutputBudgetMiddleware` 现在还会在对话稍后又读取或修改了同
  一路径时，把成功的 `write_file` 调用的 `content` 从发往模型的请求中剔除。写
  入成功后磁盘上的文件才是事实来源，而读取先于写入的拦截会强制在下一次修改前
   `read_file`，因此历史副本是冗余的，长篇的报告撰写 run 会把每个章节携带两遍。
  最新的 `tool_output.keep_recent_writes` 次成功写入（默认 1）始终可见，
  `str_replace` 的负载从不改动，已存储的历史、回执与 run 日志都会保留原始参数。
  由 `tool_output.elide_superseded_writes`（默认开启）与
   `tool_output.superseded_write_min_chars`（默认 2000）控制。([#5374])

- **agents：**自定义智能体的 `config.yaml` 接受 `memory_enabled: false`，以把
  该智能体作为无状态的执行 worker 运行；省略时默认为 `true`。该退出选项只把该
  智能体从记忆生命周期中移除——召回记忆注入、被动捕获、
  `memory_search` / `memory_add` / `memory_update` / `memory_delete` 工具以及
  工具模式的记忆指引全部被抑制，自动摘要与手动 `/compact` 也会跳过持久记忆刷写。
  关闭一个已有智能体只清除 checkpoint 状态中被冻结的、由服务端标记的记忆提醒：
  日期提醒、真实的用户消息与未标记的相似内容都会保留，其他每个智能体的全局记忆
  设置都不受影响。([#5167])

- **runtime：**`ToolProgressMiddleware` 的干预现在可在持久的 run 事件流中审计。
  每次生效的 `warn`、`block`、`recover` 或更晚调用的 `reset` 阶段转换都会持久
  化一条新的 `middleware:tool_progress` 事件；此前这些重规划提示、工具状态提升
  与短路都消失在进程日志中，因此持久化的 run 无法显示模型是自行恢复的还是由运
  行时护栏干预的。只记录有界的决策元数据——状态与恢复词汇表来自规范的
   `tool_result_meta` schema，工具参数、结果内容、提示词以及由内容派生的哈希从
  不进入事件。子智能体与其他 recorder 归属键在 Gateway 与嵌入式 worker 边界处
  都由服务端持有，因此调用方无法伪造持久归属。事件只在 ToolProgress 启用时出现，
  而它默认仍处于关闭状态。([#5214])

- **subagents：**持久化的 `batch_task` 条目现在接受与普通 `task` 委派相同的可
  选 `acceptance_criteria`，因此批处理 worker 无法再声称某个缺失的交付物存在却
  仍作为成功条目落地、且没有任何记录在案的检查。判据在持久化前会被规范化（20
  条可用条目、中性化后 500 个字符；空值变为 `null`），并在租约恢复后保留；已完
  成的执行会复用现有的确定性检查器，对照归属方作用域内的线程文件与已记录的测试
  命令证据。条目查询与 JSONL 导出新增可空的 `acceptance_criteria` 和单独校验的
   `acceptance_verdict`（`holds`、`does not hold` 或 `UNVERIFIED`）：一个已完
  成、带有报告、缺少 CSV 且含不受支持的质量声明的条目会保持 `succeeded`，并带
  上这三个叶子，也不会被自动重试。没有判据的条目与遗留行不报告任何结论。
  ([#5289])

- **subagents：**`task(context_mode="snapshot")` 让委派可以携带派发时刻所保留
  的父对话副本，而不只是委派的提示词。快照模式在委派校验之后、子项设置之前捕获
  对话内容与 `summary_text`，因此被拒绝的委派不会序列化任何内容，之后父对话的
  编辑也不会传到子项。它被渲染为任务之前一条独立的历史 `HumanMessage`，保留纯
  文本、文本块、带匹配结果的历史工具调用描述以及可序列化的媒体输入；不可序列化
  的媒体会变成一条显式的省略声明，而父级系统消息、隐藏的框架状态（包括注入的记
  忆与 todo 状态）、推理块、执行元数据与待处理的工具调用都被排除。子项保留自己
  的角色、模型、工具与技能限制，父级工具帧从不进入它的执行历史，因此父级操作无
  法填充子项的回执、执行步骤或 bash 证据。`context_mode="isolated"` 仍是默认值，
  `batch_task` 条目仍要求自包含的提示词。([#5367])

- **context：**可选的任务笔记与压缩历史召回，由 `task_continuity.enabled`（默
  认 `false`；配置 schema 新增该小节并带禁用默认值）控制。启用后，`task_note`、
  `history_search` 与 `history_read` 会在现有授权与技能策略下对标准主智能体和
   `DeerFlowClient` 暴露，并同时支持同步与异步工具执行。`task_note` 在共享状态
  通道中保存关于约束、决策、失败尝试与下一步的简短检查点笔记，每次写入都强制执
  行笔记本容量限制与报告形态，并在持久化上下文的人类消息中渲染为已转义的历史数
  据。自动与手动压缩还会把有界的消息和工具文本——包括真正的隐藏澄清卡片答案——保
  留到沙箱挂载之外的 user/thread 本地 SQLite FTS5 归档中，随后由
   `history_search` 与 `history_read` 查询；格式错误的 checkpoint 元数据会报告
  为不可用，而不会中断模型调用或压缩，存储故障也不会影响普通压缩。这是单一任务
  内的字面召回：它不会恢复 run、跨主机复制归档，也不会创建跨线程记忆，且不引入
  任何 embedding 依赖。([#5382])

- **gateway：**Gateway 的 run 不再硬编码 100 的递归上限。那些常规任务需要更长
  智能体循环的部署此前必须让每个 API 调用方都提供请求级覆盖，而未这样做的调用
  方会在本来合法的工作上撞到 `GraphRecursionError`。现在一个可热重载的顶层
   `recursion_limit` 会在请求未指定时提供默认值（100，以保持向后兼容），显式的
  请求值仍然优先，无效的请求值回退到配置的默认值，而 `max_recursion_limit` 会
  同时限制已配置与客户端提供的值。([#5390])

- **gateway：**Gateway run 可以被要求读取一段指定的更早对话。可选的
   `read_conversation` 加上 `conversation_references` run 字段（最多三个线程
   id 或同源的聊天 URL）会授予主智能体对上一段对话的面向模型读取权限，同时继续
  当前任务；普通消息文本从不授予访问权，该授权绑定到该次 run 的引用、该 run 的
   `runs:read` 权限以及每个来源的归属。读取复用现有的转录分页与可见性规则，返
  回有界的用户与助手文本，并带上来源 id、续接游标以及截断或不可用声明，同时排
  除隐藏上下文、推理块与原始工具结果。读取器从不持久化到配置中，并在 run 结束
  时释放，因此恢复与重放需要再次提供引用；bootstrap、子智能体与普通嵌入式路径
  都不会获得它。文本上限为每条消息 4000 字符、每页 20000 字符。([#5399])

- **gateway：**对话引用现在可以由 SDK 客户端发送，并被它们检测。
  LangGraph JS SDK 的 `RunsClient.stream` 会丢弃未知的顶层字段，因此浏览器客户
  端此前根本无法发送 `conversation_references` 字段，也没有办法判断读取器是否
  启用——在关闭时无从隐藏入口。运行创建、流式与等待请求现在都接受
   `context.conversation_references`，限制相同（最多三个，每个 1–2048 字符），
  错误位置也相同，在校验前被提升为规范字段并从 `context` 中移除，因此它不会到
  达 run 上下文或被 checkpoint 的 configurable；同时发送两种写法会返回 422，而
  留在 `body.config` 中的副本仍不授予任何权限。`GET /api/features` 报告
   `conversation_references: {enabled, max_references}`，其中 `enabled` 遵循已
  配置的工具列表，因此 `config.yaml` 的改动无需重启即可生效。([#5463])

- **tools：**`list_uploaded_files` 接受可选的 `query`（大小写不敏感的文件名子
  串）与 `extensions`（`"pdf"` 或 `".PDF"`，两者都表示 `.pdf`），且两个过滤器
  都运行在 20 文件截断**之前**——而懒加载历史早已应用了该截断。此前上限作用于未
  过滤的按 mtime 排序的列表，因此在一个满是较新截图的线程里说“分析我之前上传的
  那些 PDF”会把 PDF 推进 `omitted_summary`，让智能体没有路径可交给 `read_file`；
  现在 `total_count`、`truncated` 与 `omitted_summary` 描述的是过滤后的集合。
  省略两个参数会保持当前行为，两个过滤器以 AND 组合，空值或无效值视为不过滤，
  过滤后无匹配会返回 `No uploaded files matched the given filters.`。([#5341])

- **agents：** 自定义智能体此前在 Gallery、聊天头部与欢迎页显示仅含 ASCII 的
  存储标识符，因此所有者无法用中文或其他非 ASCII 文字为智能体命名。每个
  智能体现在可以在其配置文档中，以及 create/update/read/list 各 API 中，携带
  一个可选的 `display_name`——去除首尾空白、至多 100 个字符；
  更新时省略该字段会保留原值，`null` 或空值则将其清除。该标签从智能体
  Gallery 的设置按钮进入编辑，按 Unicode 码位计数，并受一个可见的字符预算
  约束；若包含控制字符、不可见的格式字符，或仅由记号（marks）、分隔符
  （separators）与格式字符（format characters）构成，则会被拒绝；普通多语言
  文字与 ZWJ 表情仍被允许。路径、URL、运行时的 `agent_name`、归属与 React
  组件身份仍使用稳定标识符，因此无需迁移任何数据；存储中无效的取值在读取时
  会被忽略，而不会破坏 list/detail/bootstrap。([#5324])

#### 记忆
- **记忆：** 记忆合并（consolidation）合成碎片化的事实，并通过 LLM 为每条事实分
  配的 `expected_valid_days` / `staleFactsToExtend` 进行过期审查，剪除静默过期的
  事实。([#3996]、[#3860]、[#4143])
- **记忆：** 保证注入纠正事实（并优雅降级），使用户的纠正始终能触达模型。([#3592])
- **记忆：** 精简可插拔的 `MemoryManager` 接口以方便后端接入——新后端不再需要实现
  未被调用的抽象方法，DeerMem 专有的 hook 注入也移出共享工厂。([#4326])
- **记忆：** 增量式按智能体作用域的 Markdown 事实存储，按智能体隔离事实，且更新
  单条事实时无需重写或重建整个集合的索引。([#4279])
- **记忆：** 记忆消息处理新增会话水位（watermark）、无意义回合过滤与持久化队列，
  使抽取不再每回合都重新喂入完整会话。([#4447])

- **记忆：** 内置 FTS5/BM25 检索适配器，无需外部服务即可对已存记忆全文搜索。([#4360])
- **记忆：** 新增可插拔后端：通过 HTTP 接入 OpenViking 与 mem0，以及作为用户模型
  记忆 provider 的 Honcho。([#4509]、[#4528]、[#4730])
- **记忆：** 混合事实淘汰策略综合多种信号，决定容量满时应丢弃哪些事实。([#4789])

- **memory：** 可选的写入侧防护，避免把已有事实的改写再次存入记忆，因此重复的
  抽取不再以重复内容占用记忆容量与 prompt token。写入侧开关是
  `memory.backend_config.fact_dedup_enabled`（默认 `false`），另有
  `memory.backend_config.fact_dedup_similarity_threshold`（默认 `0.7`，取值
  范围 `0.5`–`1.0`）。在当前 user/agent 作用域内，
  新的同类事实会与既有事实以有界 token-Jaccard 相似度比较——对拉丁词与中文
  二元组（bigram）做词法启发式，而非语义等价判定。合并会保留既有事实的 id、
  content 与创建时间，把 `confidence` 提升到两者中较高的值，
  时刷新 `source`；`facts_merged_dedup` 计数器记录发生了多少次合并。
  成对的更正替换会绕过近似去重，移除提议会把自己的目标排除在匹配之外，
  且不会伪造任何确认信号——强化仍然需要真实的人类消息。([#5254])

#### 技能
- **skills：** 内置的图像生成技能现在可以使用兼容 OpenAI 的 Images API
  进行生成与参考图编辑，端点、模型、尺寸与输出格式均可配置。([#5389])

- **技能：** 原生 SkillScan（阶段一）在加载时静态分析技能包；`describe_skill` 支
  持延迟发现，模型按需获取技能 schema，而非一开始就加载全部技能。([#3033]、[#3775])
- **技能：** 按用户的自定义技能隔离，并配合沙箱挂载。([#3889])

- **技能：** 选中一个技能后技能列表会重新打开，便于连续附加多个技能。([#4639])
- **技能：** 可直接从“技能”设置页安装本地 `.skill` archive，并复用现有的按用户
  installer 和安全扫描。([#5039])
- **技能：** 播客生成的火山引擎音色可按说话人性别覆盖配置，默认值经过修剪、对空值
  安全。([#5156])

- **skills：** 可以从设置页导出自定义技能，包括已禁用的那些，因此备份、在多
  个安装之间搬迁或发给协作者的，都是实际安装的版本，而非原始上传的版本。
  双语预览会列出包大小、分页的文件路径、声明的依赖要求与可操作的阻塞项，
  两个新增的仅管理员 manifest 与 download 端点会将该预览
  绑定到一个修订摘要——期间被改动的包会返回 `409`，而不是给出
  过期的 ZIP。支持文件、空目录与规范化后的可执行权限能在往返中保留，
  而链接、特殊文件、不可移植的路径、嵌套的技能根与可执行二进制会被拒绝。
  导出复制的是原始保存的文件，不是脱敏步骤：它既不扫描密钥，也不
  运行技能脚本，因此凭据与账号设置仍需单独配置。([#5332])

- **skills：** 延迟技能发现现在会对候选排序，而不是把模型的整段自由文本查询
  当作一个正则表达式去匹配。设置 `skills.deferred_discovery: true` 后，
  智能体只能看到技能名称，并调用 `describe_skill` 来选择要加载的内容；
  但多词意图此前必须连续匹配：`chart visualization` 找不到
  `chart-visualization`，`analyze Python` 也找不到被描述为
  “Analyze data with Python, pandas, jupyter” 的技能，因此智能体无法加载
  匹配的工作流及其生效的工具策略。
  现在查找会规范化 Unicode、大小写与名称分隔符，并按字面意图词的覆盖率
  给候选打分，覆盖率相同时名称匹配优先于仅描述匹配，并以目录顺序
  打破平局，使结果保持可复现；模型生成的查询限制为 256 个字符与 16 个
  不同的词。`select:` 精确选择与 `+required` 名称过滤保持不变，且不涉及
  任何嵌入、模型调用或遥测。([#5369])

#### 模型与集成
- **社区工具：** 新增网络检索 / 抓取引擎——GroundRoute、Crawl4AI（`web_fetch`）与
  fastCRW provider——并新增 Browserless `web_capture` 截图工具和 Brave `image_search`
  。([#3675]、[#3821]、[#3585]、[#3881]、[#3866])
- **MCP：** MCP 工具调用支持按 server 的 `tool_call_timeout`，并提供路由提示引导
  模型选用正确的 server。([#3843]、[#4004])
- **MCP：** 新增官方 OpenViking `/mcp` 示例，通过 DeerFlow 通用 MCP 客户端暴露其
  原生工具集。([#4745])
- **社区工具：** 将“智能体化浏览器控制”作为会话的一等能力——基于 Playwright 的浏
  览器会话由智能体操作，用户可在工作区中观察或接管。([#4187])
- **社区工具：** Lark / 飞书 CLI 集成打包了运行时安装、官方 `lark-*` 技能包与交
  互式授权流程，使该集成不再依赖手动环境配置。([#3971])

- **集成：** 可在“设置 > 集成”中按用户切换 Lark/飞书应用凭据；新 App ID/Secret
  会在写入前校验，成功切换后撤销旧 OAuth token。([#4703])
- **ACP：** 支持 MiniMax Code (`mcode acp`) 作为原生外部编码智能体；ACP thought
  chunk 不再拼接进工具结果。([#4846])
- **模型：** 新增 Z.AI GLM-5.3-Flash profile，保持 thinking 始终开启并停止通用
  reasoning-effort 转发，因为该模型会拒绝关闭 thinking，且只接受自身定义的 effort
  值。([#5074])
- **社区工具：** 新增 Serply（支持 news 与 scholar 垂直搜索）和腾讯云 WSA 网络
  搜索 provider，并为 DDGS、Brave、Tavily 与 SearXNG 提供统一的原生时间范围过滤
  （日/周/月/年）。([#5023]、[#5057]、[#5099])
- **社区工具：** 新增 Sofya `web_search` 与 `web_fetch` provider——搜索结果直接
  携带每个页面的内容，并按结果设上限，使默认搜索保持内联。([#5239])
- **知识库：** 新增可选的只读 RAGFlow 检索，通过已配置的 RAGFlow dataset 暴露
  `knowledge_search(query)` 智能体工具，并提供 dataset ID allowlist，以及错误路径
  中的凭据和 dataset ID 脱敏。([#4955])
- **知识库：** 新增可选的只读 LightRAG 检索，作为同一 `knowledge` 组的另一个
  `knowledge_search(query)` provider——运营方通过配置哪个条目来选择 RAGFlow 或
  LightRAG。它调用 LightRAG 的结构化 `/query/data` endpoint（不做 LLM 生成），将
  排序后的 chunk 格式化为带引用编号的文本，可选的 `X-API-Key` 在所有模型可见路径
  中脱敏，服务端错误消息会映射为可操作的工具错误。([#5209])

- **models：** 新增按用户区分的收藏层，让常用模型触手可及，且不会改变当前选中
  或默认的模型。紧凑的两行模型列表现在在主聊天与 Side Chat（侧边对话）中都是
  锚定式下拉，每行带一个行内星标；收藏会排进第一组，但不会选中任何模型，
  也不会关闭选择器，并按已登录用户持久化，支持跨标签页同步，以及恢复暂时
  不可用的条目。原有的搜索框被移除，这是有意的简化，且没有单独的管理模式。
  ([#5441])

- **models：**有界并发并不限制请求速率：多个并发 run 仍可能耗尽某个 provider
  的每分钟请求配额，而分发前没有任何机制来对需求限速，因此 429 才是出错的第一
  信号。新增可选的 `models[].request_admission` 配置块，通过进程本地的队列放行
  模型调用，接受 `requests_per_minute`（必填）、可选的 `group`（默认为模型配置
  名）、`max_wait_seconds`（默认 `300`）与 `max_queue_size`（默认 `256`）；在
   60 RPM 下放行至少间隔一秒，而空闲期不会积累突发额度。同一个有界 FIFO 由同步
  调用方、独立的 asyncio 事件循环以及显式组内的每个模型实例共享，它们的策略必
  须一致——冲突的设置会在构造时失败并需要重启。取消与超时会丢弃一个等待者而不消
  耗一次放行，队列已满则会在分发前失败。该限制器通过 LangChain 的
   `BaseChatModel` 钩子挂载，因此智能体模型、invoke 与 stream 路径以及工厂创建
  的辅助模型都在覆盖范围内；工厂会把策略从 provider 参数中剥离，并把暴露给
   SDK 的 `max_retries` 设为零，使重试无法悄悄绕过钩子——现有的智能体中间件重试
  会重新进入放行队列，而非中间件调用方则会失去 SDK 重试。预算按进程计算，因此
  运维方必须把账户配额在 worker、副本与其他客户端之间划分；限制器统计的是请求
  而非 token，未配置的模型行为与之前完全一致。([#5432])

#### MCP
- **MCP：** 新增持久任务运行时：长时工具任务通过持久 driver 跨 Gateway 重启继续，
  进度与完成通知显示在聊天 UI 中。([#4665]、[#4690]、[#4833])
- **MCP：** 共享 MCP server 可注入按用户区分的凭据；未映射用户默认拒绝，存储的
  凭据在 Gateway API 响应中脱敏。([#4868])
- **MCP：** 新增按 server 的 `tool_name_prefix`，让已自行命名空间化工具的 server
  保留原始工具名；默认行为不变。([#4624])
- **MCP：** “设置 > 工具”现在可以通过定向 Gateway endpoint 新增、编辑和删除 MCP
  server；复制粘贴 JSON 的工作流会保留高级字段和已脱敏的 secret placeholder。
  ([#5022])
- **MCP：** 共享 HTTP/SSE server 可通过 `headers_from_context` 将请求作用域的
  secret 映射为 header：调用方在 `config.context.secrets` 中提供每次请求的值，
  配置只存储键名，缺失值默认拒绝。([#5010])
- **mcp：**`extensions_config.example.json` 中新增一个可选的
   `parallel-search` server 条目（`https://search.parallel.ai/mcp`，HTTP，默认
  无认证），默认禁用；启用后会暴露 `parallel-search_web_search` 与
   `parallel-search_web_fetch`，并文档化可选的 Bearer 认证。([#5028], [#5501])

- **MCP：** `extensions_config.example.json` 新增可选的 `parallel-search` server
  条目（`https://search.parallel.ai/mcp`，HTTP，默认无鉴权），默认禁用；启用后会
  暴露 `parallel-search_web_search` 与 `parallel-search_web_fetch`，并文档化可选
  的 Bearer 认证。([#5028])

#### 渠道
- **渠道：** 把 IM 的 `channel_user_id` 以 `DEERFLOW_CHANNEL_USER_ID` 暴露给沙箱
  命令。([#3926])
- **渠道：** 对同一会话的密集消息进行排队，并在批次间保留话题卡片预览。([#3988])

- **渠道：** 入站 webhook 去重迁移到 Postgres，使多个 Gateway Pod 可同时服务同一
  IM 渠道而不重复处理事件。([#4210])
- **渠道：** 钉钉入站消息支持文件与图片附件。([#4423])
- **渠道：** 新增 Buzz (Nostr) 渠道连接器及配套前端体验。([#4649]、[#4727])
- **渠道：** IM 命令 `/agent list` 与 `/agent use <name>` 允许会话切换到 owner 的
  自定义智能体：选择会持久化到会话元数据（重启后恢复）并优先于过期的渠道默认值，
  IM 创建的会话在 Web UI 打开时路由到同一智能体；同时 `/agent` 在斜杠技能解析器
  、前端与 TUI 中保留，避免任何技能遮蔽该命令。([#5168])

#### 认证与防护
- **认证：** 通用 OIDC / SSO 认证，并支持 Keycloak。([#3506])
- **护栏：** 已认证的运行时上下文在 `GuardrailRequest` 中暴露，安全干预以 run 事
  件的形式持久化。([#3665]、[#3837])
- **认证：** “保持登录”选项，配合统一的会话 cookie 策略（HTTPS 下使用持久化 `Secure`
  cookie，公网 HTTP 下使用会话 cookie）。([#4255])
- **认证：** 部署方可关闭本地自注册，将新账号限制为仅通过 SSO / OIDC 开通。([#4311])
- **鉴权：** 内置 RBAC 鉴权 provider 与统一工厂，并在装配期（模型可见前移除工具
  ）与运行期（拒绝被禁用的调用）双重强制执行工具鉴权。([#4260]、[#4370])

- **鉴权：** Gateway 路由权限改由已配置的 `AuthorizationProvider` 推导，不再使用
  固定表。([#4439])
- **鉴权：** 模型权限会在 Gateway 路由和智能体运行时双重执行，获取沙箱时还会校验
  `sandbox:execute`。([#4540]、[#4911])
- **鉴权：** `GET /auth/me` 现在返回调用方的生效路由权限（RFC #4063 阶段 4），直接
  读取认证中间件在每个已认证请求上标记的 `AuthContext`——不产生额外的 provider
  评估——使前端能隐藏调用方角色无法执行的操作。([#5228])

- **authz：**被拒绝 `threads:delete` 或 `runs:cancel` 的角色此前仍会看到线程行
  的删除菜单项、侧边删除按钮与一个可用的输入框停止按钮，于是 UI 提供了一个
   Gateway 的 `@require_permission` 守卫只会拒绝的操作。前端现在消费
   `GET /auth/me` 报告的生效权限并隐藏删除入口，并在流式输出时禁用停止按钮，同
  时用 `aria-label`/`title` 标明权限边界。强制逻辑没有变化——Gateway 守卫仍是唯
  一决策点——而缺失、为 `null` 或尚未加载的权限列表会被当作宽松处理，因此新旧后
  端混布的部署绝不会隐藏调用方仍可执行的操作。([#5294])

#### 沙箱与 provisioner
- **沙箱：** 新增 E2B 与 BoxLite（micro-VM）沙箱 provider；BoxLite 自带预热池。([#3883]
  、[#3940]、[#3951])
- **provisioner：** ClusterIP Service 与按技能作用域的 PVC 挂载，并支持配置沙箱
  容器端口。([#4016]、[#3928])

- **沙箱：** 新增云沙箱 provider：Tenki 与 OpenSandbox。([#4382]、[#4877])
- **沙箱：** K8s provisioner 模式新增可选的 lark-cli 凭据 broker sidecar，将 Lark
  应用密钥与 OAuth token 移出沙箱文件系统；沙箱只看到转发命令的 shim。默认关闭。
  ([#4501])
- **沙箱：** E2B mount 上传的 wall-clock deadline 可通过
  `mount_upload_deadline_seconds` 配置（默认 120 秒）。([#4876])
- **沙箱：** E2B 沙箱创建后会携带结构化的 `MountUploadResult`（`truncated`、
  `reason`、上传统计），并在同进程内的 warm-pool 回收后保留——挂载上传因资源限制
  被截断的情况可以在代码中观察，而非只出现在 Gateway 日志。([#4884])
- **沙箱：** 本地 Docker AIO 沙箱新增可选的受控出网：`sandbox.network.mode` 支持
  `isolated`（每个沙箱独立内部 bridge，无出站路由）与 `allowlist`（同样的 bridge
  加上自行解析目标的域名 allowlist HTTP(S) 策略 sidecar，拒绝 IP 字面量与 ECH）；
  被拒绝的公网域名可通过人工输入卡片批准（临时授权或本沙箱内永久允许），非交互
  run 默认失败，受限模式下沙箱 API 也不再直接发布。要求 Docker Engine 28+；
  `open` 仍是默认值。([#5152])

#### 扩展与插件
- **扩展：** 新增 out-of-tree Python 扩展系统，可贡献中间件、任务生命周期与系统模型
  observer、Gateway 服务和 HTTP 路由，并用 `deerflow extensions` 管理。([#4636]、
  [#4684]、[#4780])
- **扩展：** 扩展可观察消息来源、中间件策略、智能体装配指纹、上下文压缩、护栏决策
  和工具的 MCP 来源。`deerflow-extension-api` 升至 0.2.0，0.1 扩展会在启动时被拒绝。
  ([#4863])

- **extensions：**`extensions.middlewares` 条目除了现有的
   `module.path:ClassName` 字符串外，还可以写成 `{class, kwargs}`，`kwargs` 会
  传给构造函数。需要设置阈值、请求头名称或任何其他参数的运维方管理中间件，不再
  必须为了设定一个值而硬编码一个子类。字符串条目仍以无参数构造，空的类路径会在
  配置校验时被拒绝，而不是留到智能体创建时才失败，像 `apply_to` 这样的未知字段
  也会被拒绝。([#5312])

- **extensions：**`deerflow extensions upgrade SOURCE`（也以
   `make extension-upgrade SOURCE=...` 暴露）会替换一个受管理的本地快照，或为
  已在 `extensions` 组中的依赖重新固定版本，并沿用现有的 `plugins:` 记录，使其
  私有的 `config` 与 `required` 得以保留。迁移到更新的固定版本此前意味着先
   `remove` 再 `install`，而 `remove` 会删除整条记录——包括密钥——而已经快照过的
  本地目录若不手工编辑受管理的副本根本无法重新安装。普通的 `install` 没有变化，
  仍会拒绝已存在的本地快照；升级未安装的来源会以安装提示的方式失败关闭；失败的
  升级会恢复先前的快照，即使并发的 `pyproject.toml` / `uv.lock` 编辑阻止了依赖
  文件回滚。([#5347])

- **extensions：** 新增可选的 `RunEvidenceReader` 契约，让 Gateway 扩展可以
  直接得知自上次查看以来发生了什么变化，而不必再反复对齐整个 thread：由宿主
  持有的单调递增 cursor 持久地发现 changed-run，另有按 run 限定范围的事件分
  页，以及具备权威性的状态读取。cursor 不透明、带版本、绑定作用域、可安全重
  放，对使用数据库支撑的存储而言还是持久的；分页按 `(change_seq, run_id)` 排
  序，而不是从 thread 作用域的事件序号或时间戳推断全局顺序；进度快照与租约心
  跳不会推进这个时钟；删除操作不产生 tombstone，因此消费方需要轮询状态，并把
  缺失的 run 视为不存在。既有扩展不受影响，因为
  `ExtensionRuntimeDeps.run_evidence_reader` 默认为 `None`；无法提供某一页的
  存储会显式失败，而不会返回一个具有误导性的空页。生产环境的 reader 以 app
  为作用域，并为受信任的运营方扩展提供全局跨用户可见性；它会脱敏事件元数据，
  但保持内容不变。([#5405])

#### 持久化
- **持久化：** 可通过 `postgres_schema` 选择自定义 PostgreSQL schema；ORM、LangGraph
  checkpointer 与 store 表均创建在其中，启动时自动创建。([#3442])

#### 前端
- **前端：** 支持对助手回合进行分支，以及针对引用追问的侧边对话。([#3950]、[#3934])
- **前端：** 支持重新生成最新回答。([#3637])
- **前端：** 引用来源证据面板、智能体 run 的工作区变更评审，以及可视化的 `ask_clarification`
  卡片。([#3907]、[#3945]、[#3956])
- **前端：** 语音输入、方向键回溯 prompt 历史、输入框内容润色，以及“（思考了 N
  秒）”思考时长标签。([#4036]、[#3718]、[#3986]、[#3627])
- **前端：** 用 `agents_api` 特性开关控制智能体 UI 的可见性，并在后端与 UI 中持
  久化 AI 回合时长。([#3769]、[#3663])
- **前端：** 将斜杠技能（slash-skill）激活渲染为内联标签（chip）。([#3981])
- **前端：** 本地化的 AI 辅助声明。([#4374])
- **前端：** 支持置顶最近会话。([#4442])
- **前端：** 在输入框中校验 `/goal` 目标长度。([#4337])

- **前端：** 实时显示上下文窗口使用量。([#3183])
- **前端：** 可原地编辑并重新运行最近一次用户回合。([#4377])
- **前端：** 澄清卡片待处理时仍可输入并发送回复。([#4530])
- **建议：** 可通过 `suggestions.max_suggestions` 配置后续建议数量（默认 3）。([#4533])
- **Artifact：** 可在 artifact 面板中内联编辑文本 artifact。([#4596])
- **Artifact：** Markdown artifact 可在新窗口 reader 中以渲染形式打开（并提供
  “查看源文件”和“下载”fallback）；一次 run 中展示的所有文件也可根据该 run 的
  投递回执打包下载为 zip。([#5056]、[#5117])
- **前端：** 自定义智能体聊天支持 Browser Live。([#4719])
- **前端：** 新增长会话大纲：超过 5 个用户回合后，紧凑侧边菜单会列出会话中的问题，
  支持跳转并跟踪当前章节。([#5025])
- **前端：** 定时任务可复制为可编辑草稿，保留配置但不带 run 历史。([#5064])
- **会话：** 分支会话自动使用 `Title (2)`、`Title (3)` 等编号区分标题，最近会话
  列表以树形连接线展示父子关系。([#4983])
- **前端：** 支持归档与恢复会话：侧边栏 Archive 操作配 Undo toast、搜索栏上方的
  “最近会话 / 已归档”标签页，以及按会话的恢复控件；SQL 与 Memory 存储在分页前
  应用归档过滤，同时保留消息、文件、链接、置顶状态与当前 URL。([#5236])
- **项目：** 项目工作区组织会话（Projects MVP 阶段一）：侧边栏 Projects 区块支持
  平铺 / 分组列表模式，项目详情页带分页的会话列表，项目内新建聊天会预创建线程并
  归属该项目，run 永远不会落到所选项目之外；分支继承项目归属、支持在项目间移动
  ，并提供项目的创建 / 重命名 / 归档 / 恢复 / 删除。([#5265])
- **Artifact：** 已完成的 CSV/TSV artifact 以有界表格预览（最多 200 行 × 50 列，
  每页 50 行，吸顶表头，可选首行表头），解析在后台线程进行、复用现有 1 MiB range
  加载器——字面字符串、前导零与多行带引号单元格都得以保留，长单元格可在可复制的
  对话框中打开，源码视图一键切换。([#5284])

- **title：** 仅含附件的首回合现在会得到真正的标题，而不是千篇一律的
  `New Conversation`，因此以文件开头的对话既可区分也可检索。当首个回合只携带
  一个通过校验的附件时，清理后的文件名会成为本地标题；携带多个附件时则生成类
  似 `2 files uploaded` 的计数；用户自己撰写的文本仍然优先作为标题来源，而在
  没有可用合法文件名时仍回退为 `New Conversation`。本地标题在配置的标题模型
  路径之前返回，因此仅含附件的回合不再需要为一次 LLM 调用付费。文件名只从上
  传中间件填充的 `uploaded_files` 状态中读取，客户端元数据不受信任，并且会做
  清洗：剥离控制字符与多余空白，保留普通 Unicode 字符和百分号，长名称在保留
  扩展名的前提下截断。这取代了此前 `<current_uploads>` 标题修复特意保留的
  `New Conversation` 回退行为。([#5304])

- **projects：** 项目 MVP 第二阶段让项目真正发挥作用，而不只是给文件夹起个名
  字。项目说明此前会被存储、可以编辑，却没有任何东西读取；现在它会在每个成员
  线程的 run 中作为有界的 user 角色 `<project>` 块送达模型，且只出现在该 run
  的请求里，永远不会进入系统提示词或持久化历史；重命名会在下一次 run 生效；
  超长文本会在写入时被拒绝，而不是被截断。每个项目的文档架新增 `Documents`
  标签页（上传、带来源信息的列表、预览、下载、移入回收站、按内容哈希去重），
  智能体可按需通过 `list_project_documents` / `read_project_document` 读取
  ——这些工具只在项目 run 中注册，且仅支持文本。此外还支持双向提升：
  `Save to project` 把任意线程文件连同来源信息复制到文档架，
  `Attach to thread` 则通过常规上传管道把文档架中的文档重新摄入一次对话。只
  读的对话文件视图会聚合各成员线程的上传文件与产物，项目删除也终于有了回收站
  这一层级。([#5443])

- **frontend：** 调试模式下可以查看通用调用与 MCP 调用的工具详情。这些步骤此
  前只显示一个标签，尽管浏览器早已收到它们的输入与结果，很难看清工具之间究竟
  传了什么。`Token Usage → Debug` 现在会带出一个折叠的 `Tool details` 面板
  ——对没有 token 统计数据的调用同样如此——展示工具名称、call ID、输入，以
  及原始结果或明确的错误，并配有复制操作与中英文标签。内容只在展开时才格式化，
  文本长度、嵌套层级与已访问的值都有上限，因此大体积载荷不会让面板卡住。
  ([#5309])

- **frontend：** 对话现在可以从输入框中引用。附件按钮旁边新增了
  `Reference a conversation` 按钮，仅当 `/api/features` 报告该能力时才渲染，
  并会打开一个选择器，其列表与侧边栏使用的最近会话列表相同——从不会提供当前
  对话，并以报告的 `max_references`（目前为 3）为上限，超过上限的行会被禁用，
  而已选中的行仍可点击以移除。被附加的对话在输入框中显示为可移除的 chip，在
  对话记录中则是指回来源的只读 chip。引用是按消息生效的：不随草稿保存，发送
  或切换线程时清除，重新生成或编辑某个回合时会不带引用运行，除非重新附加。
  ([#5465])

- **frontend：** 能力管理从设置中迁出，成为工作区侧边栏里独立的
  `Capability Center`。此前 MCP server、已连接应用授权与技能都挤在账号和外观
  偏好旁边，既难以找到，也让设置对话框难以扫读；现在它们集中在同一个页面上，
  其中 `Plugins` 合并了 MCP 管理与 Lark/飞书应用的安装与授权，`Skills` 提供
  `Built-in`、`Community`、`My skills` 与 `All skills` 四种视图，支持可搜索
  的卡片、启用开关、文件导入、创建以及自定义技能导出。设置保留其余七个分区，
  API 契约与权限均未改变，旧的 `?settings=tools|integrations|skills` 入口被
  移除。([#5468])

#### 可观测性与工具
- **可观测性：** trace-id 关联与增强日志，以及通过 Monocle 实现的智能体可观测性
  。([#3902]、[#4024])
- **工具：** 类 Hermes 的终端工作台（`deerflow` CLI，基于 `DeerFlowClient`），以
  及脱敏的社区支持包（support-bundle）生成器。([#3760]、[#3886])
- **安装向导：** 安装向导现在会询问 OpenAI 兼容的 gateway 模型是否支持 thinking
  ，并新增火山引擎 Coding Plan 快速安装路径。([#3428]、[#4141])
- **TUI：** `clear` 命令。([#4306])

- **TUI：** 支持透明终端背景。([#4631])
- **网关：** 新增 `GET /health/ready` 就绪探针，执行有界的数据库 `SELECT 1`，
  数据库不可达时返回 503（memory 后端返回 200 `not_configured`）；`/health` 仍为
  纯存活探针，生产 compose 的健康检查也改用就绪探针。([#5166])
- **可观测性：** 延迟工具晋升（routing-hint 自动晋升与显式 `tool_search`）会以
  隐私最小化的 `middleware:tool_promotion` run 事件持久化（工具名、来源、数量、
  智能体归因；不含查询、schema 或结果），且仅在技能策略过滤之后观测，被拒绝的
  schema 不会被报告为生效晋升。([#5183])

- **client：** 上下文压缩把结果存放在 `messages` 之外的
  `ThreadState.summary_text` 中，但嵌入式客户端的 `values` 事件只选择了
  `title`、`messages` 与 `artifacts`——因此 Gateway 之外的消费方（例如基准
  测试运行器）无法通过公开事件流观察到该摘要。现在每个嵌入式 `values` 事件都
  会携带 `summary_text`，缺失时为 `None`，并把更新、重复与清除作为状态快照转
  发。消息序列化、AI-delta 去重、工具产物与用量记账均未改变，也没有暴露任何
  checkpoint 内部实现。初始快照本身就可能包含恢复出来的摘要，因此仅凭取值变
  化并不能断定发生了一次压缩事件。([#5249])

### 变更

- **前端性能：** 保持公共根页面和本地化文档静态化；懒加载关闭的工作区面板及编辑器/
  高亮依赖；增量推导流式消息状态；限制流式 Markdown 工作量；虚拟化超长消息与聊天
  列表；暂停屏幕外装饰效果，并对代表性路由设置 JS/CSS 预算。
- **浏览器：** 协商二进制 Browser Live JPEG 帧，兼容旧 JSON/base64 协议；每次刷新
  只呈现最新帧，并撤销已替换的 object URL。
- **Artifact：** 普通文本 artifact 支持 HTTP byte-range 流式读取；Web UI 初始预览
  限制为 1 MiB，用户显式请求后才加载完整文件。
- **沙箱：** Helm chart 现在默认将每个沙箱的 Service 设为 `ClusterIP` 而非 `NodePort`
  ，因此代码执行沙箱只能通过集群内 Service DNS（`http://sandbox-<id>-svc.<ns>.svc.cluster.local`
  ）访问，不再绑定到每个节点（包括 GKE / EKS / AKS 上外部可达的）网卡。升级时现
  有 chart 安装会从 NodePort 切到 ClusterIP。如需保留原有可达性（外部探测命中 30xxx
  端口，或 gateway 不在 K8s 的 Docker-Compose / 混合部署路径），请设置 `provisioner.sandboxServiceType:
  NodePort`（必要时配合 `provisioner.nodeHost`）。provisioner 本身不变（自 #4016
  起已按模式感知）。([#4190])
- **技能：** 处于激活态的限制型技能若要委派给子智能体，必须在 `allowed-tools` 中
  显式声明 `task`。只读发现基础设施（`tool_search` 与 `describe_skill`）仍可用，
  但无法为被禁用的业务工具授予 schema 可见性或执行权限。([#4098])
- **记忆：** 抽象化之前位于顶层的 `memory.*` DeerMem 字段（`storage_path`、`max_facts`
  、`debounce_seconds`、`model_name`、`token_counting`、`staleness_*`、`consolidation_*`
  等）在加载时会**带告警自动迁移到 `backend_config`**，因此升级不会静默地把自定
  义配置回退为默认值（`model_name` -> `backend_config.model.model`）。将它们移到
  `config.yaml` 的 `memory.backend_config` 下即可消除告警。([#4122])
- **记忆：** 新增 `memory.mode`（`middleware` | `tool`）；`tool` 模式会注册供模
  型直接调用的记忆工具（`memory_search`/`add`/`update`/`delete`），取代被动的逐
  回合摘要。`manager_class` 解析改为快速失败（未知后端时抛出 `ValueError`，而非
  静默回退）。([#4023])
- **中间件：** 声明式分层中间件构建器；`ThreadData` 现在先于 `Uploads` 运行。([#3809])
- **沙箱：** 宿主机到虚拟机的输出脱敏正则现在统一归属，消除重复的模式编译。([#4108])
- **文档：** `AGENTS.md` 成为智能体指引的权威来源，`CLAUDE.md` 通过 `@AGENTS.md`
  导入；模块指南同步刷新。([#3770])

- **记忆：** OpenViking 后端改用官方适配器；旧 trusted-mode 的 `auth_mode`/`account`
  字段会被拒绝，改用绑定凭据的 USER API key。([#4707])
- **网关：** 在 run-event journal 出现之前创建的会话，会在首次新 run 前把 checkpoint
  历史回填为 seed event，使旧会话升级后仍可见且顺序正确。([#4590])
- **智能体：** 子智能体委派改按净收益路由；除非并行延迟、专长能力或上下文隔离明确
  有益，否则主智能体默认直接执行。([#4384])

### 修复

- **nginx：** 把 600 秒读取超时扩展到其余两个会等待 Gateway 的 location，它们在线程路由的修复
  之后仍沿用 nginx 默认的 60 秒。`/api/` 兜底 location 之后：无状态的 `POST /api/runs/wait`
  阻塞在同一套运行完成等待上，并在客户端断开时取消该运行，因此等待超过 60 秒的 API 调用方会
  同时收到 504 **并且**运行被取消；输入框的 `POST /api/input-polish` 则等待一次性模型调用。
  `/api/skills` 之后：安装 `.skill` 压缩包会对其中每个文件各做一次 LLM 安全扫描，自定义技能的
  编辑与回滚各再做一次，它们都没有自己的超时；此前只有同级的 `/api/skills/install/upload`
  拿到了更长的超时，因此同样的安装经由 `POST /api/skills/install` 会在 60 秒失败。
  Docker、本地开发与 Helm 配置均已应用。([#5524])
- **前端：** 项目会话行上的 `…`（kebab）菜单不再溢出侧边栏。在侧边栏的按项目分组模式下，
  缩进的嵌套菜单继承了 `SidebarMenu` 的 `w-full` 又额外带着 `ml-4`，实际宽度是"100% + 16px"，
  其绝对定位的 `right-1` 操作按钮因此落到侧边栏边缘之外——活跃项目分组下的行被裁剪，Archived
  分组下双层缩进的行则完全看不到按钮；扁平会话列表（唯一不带缩进的菜单）不受影响，这也是问题
  此前未被发现的原因。两个嵌套菜单现在改用 `w-auto`，块级 flex 容器按"剩余宽度减去外边距"填充。
  除布局修复本身外，行为、数据与 API 均无变化。([#5682])
- **持久化：** 修复静默跳过了 run-change clock schema 的数据库。`0023_run_change_seq` 被插到了
  已经发布的 `0023_user_preferences` 修订之前，因此在该修订点（或之后）盖章的数据库会把它当作
  已应用的祖先而从不执行——`run_change_clock` 表与 `runs.change_seq` 列永久缺失，第一次删除会话
  （任何 run-store change-clock 递增）就会以 `no such table: run_change_clock` 失败。新增的
  `0025_repair_run_change_seq` 修订在升级时重新应用同一份带守卫的 DDL，在形态健康的库上空操作。
  `RunChangeClockRow` 与 `UserPreferenceRow` 也已注册进 ORM 模型注册表，`create_all` 与
  autogenerate 通过显式导入（而非模块副作用）看到所有表。([#5517])
- **后端：** 为 LangGraph 兼容的 `POST /api/assistants/search` 增加分页校验。此前 `limit` 与
  `offset` 直接用于 Python 切片，`offset: -1`、`limit: 0` 之类的非法值乃至过大的 limit 都会返回
  `200` 和误导性的结果，而不是在 API 边界被拒绝。现在 `limit` 必须落在兼容范围的 1~1000 内，
  `offset` 必须非负；非法请求返回 `422`。([#5506])
- **模型：** Claude Code 凭据加载器现在能防护格式错误的 `claudeAiOauth` 容器。
  `~/.claude/.credentials.json` 可能是合法 JSON 但 `claudeAiOauth` 的值不是对象——部分导出遗留的
  `null`、原始字符串、数组或数字——此前提取器会对它调用 `.get`，从
  `ClaudeChatModel.model_post_init` 抛出 `AttributeError` 并中断模型构造，与该模块文档声明的
  "优雅降级"行为相反（同属模型加载器的 Codex 一侧早已对同样形态做了防护）。现在顶层 payload
  或 `claudeAiOauth` 值不是对象时，会以 debug 级别记录并视为"此来源没有凭据"，加载流程继续尝试
  下一个来源，所有来源都不可用时最终返回 `None`。([#5494])
- **事件：** 删除会话时保持 DB 写锁的代际稳定。`DbRunEventStore` 用一把 `asyncio.Lock` 串行化
  每会话的序列号分配，而 `delete_by_thread()` 只要发现 `lock.locked()` 为假就把锁从注册表移除
  ——但 `asyncio.Lock.release()` 会先清除锁定状态、再让排队的等待者恢复运行，删除若恰好落在这个
  交接窗口内，就会在已入队的等待者仍引用旧锁时移除注册表项。随后同一会话的新写入者会创建新一代
  锁，两个写入者可能各持一把锁并行推进，破坏围绕 `max(seq) + INSERT` 的单进程串行化保证。现在
  注册表改为弱引用，已入队的持锁者/等待者在自己排空之前锁仍可被发现；另用单独的强引用 pin 维持
  正常运行中"每会话一把锁"的既有行为，删除只回收 pin。([#5462])
- **setup：** BOM 前缀配置中的自定义 sandbox 镜像现在会生效。`setup-sandbox.sh` 用 `^sandbox:`
  去匹配仍带着 UTF-8 BOM 的首行，匹配失败后静默选择并拉取默认镜像，而运行时 YAML 加载器其实
  接受同一份配置。脚本现在在进入镜像选择流程前剥离首行开头的 UTF-8 BOM，未引入新的运行时依赖。
  ([#5515])
- **网关：** 关停时的运行排空在重复取消下得以存活。`_drain_inflight_runs()` 会对
  `RunManager.shutdown()` 任务加 shield 并再次 await，但第二次 `Task.cancel()` 若落在第二个
  shield 尚未完成时，会打断 helper 自身，让 lifespan 在运行任务仍在排空时继续退出——恰好重新
  打开该排空机制要防止的资源顺序问题：checkpointer 开始拆除后，运行任务可能仍在写 checkpoint。
  现在 helper 会强持有已启动的 shutdown 任务并反复 shield 直至其到达终态，记住首次调用方取消
  并在有界排空完成后再传播；排空自身失败时的日志与错误行为保持不变。([#5487])
- **模型：** Codex 的无效工具调用现在与其工具结果成对重放。Codex 模型发出 `arguments` 不是
  合法 JSON 的 `function_call` 时并不会让本轮失败：调用被记入 `invalid_tool_calls`，由
  `DanglingToolCallMiddleware` 以占位 `ToolMessage` 应答，模型看到的是可恢复的工具错误。但
  Codex Responses 序列化器只对有效的 `tool_calls` 生成输入项，占位结果作为
  `function_call_output` 到达 provider 时，同一请求里没有与之配对的 `function_call`，而
  Responses API 要求二者成对——中间件本要恢复的那个场景反而以 provider 报错收场，而不是重试。
  Chat Completions 系 provider 经 LangChain 转换器本就会这样重放无效调用，OpenAI 兼容路径的
  同类失败也已在中间件层修复；现在 Codex 请求同样把 `invalid_tool_calls` 作为 `function_call`
  输入项与有效调用并列重放。有效调用路径、解析侧与中间件均未改动。([#5509])
- **nginx：** 需要等待模型调用的线程路由不再在 60 秒时失败。浏览器直接调用 `/api/threads/*`，
  而该 location 没有设置 `proxy_read_timeout`，因此沿用 nginx 默认的 60 秒，而 `/api/langgraph/`
  允许 600 秒。较慢的 `/compact` 会返回 504，但 Gateway 仍会继续执行并保存压缩结果，于是 UI
  对已经生效的操作显示错误，诱使用户重试并再次压缩。`/suggestions` 也受同一限制，`/runs/wait`
  则会在 nginx 断开连接时取消其运行。Docker、本地开发与 Helm 配置现在都为该 location 允许 600 秒。([#5505])
- **middleware：** 循环检测不再中断正在分段读取文件的智能体。`read_file` 调用
  此前按 200 行的分桶建键，因此短于一个分桶的读取都会塌缩到相邻分桶上：连续
  五次 40 行的读取哈希完全相同，会触发硬停止，使 run 以强制最终答复和
  `stop_reason=loop_capped` 结束——而这正是 `read_file` 自身的截断提示
  要求模型去做的分段读取。现在的键使用精确的行区间，省略的 `end_line` 保持
  "读到末行"的开放语义，不带范围的读取与显式 `start_line=1` 仍共用同一个键。
  重复同一区间仍会在原有阈值被拦下，边界抖动的读取循环仍由按工具类型计数的
  频率层覆盖。
  ([#5486])

- **subagents：** 让 `max_turns` 名副其实——表示运维人员所理解的轮次。它此前被
  直接当作 LangGraph 的 `recursion_limit` 传入，而后者统计的是 super-step，
  每个图节点算一步；而 `create_agent`
  又会为每个中间件生命周期钩子编译出一个节点，因此在
  子智能体的中间件链上一轮要花掉 7~8 步：内置 `general-purpose` 的
  `max_turns=150` 实际只买到约 18 轮带工具调用的轮次，随后以
  `turn_capped` 结束；每往链上加一个中间件，有效预算还会再缩水一次。现在
  执行器会按实际装配出的中间件链的每轮节点数来换算配置的轮次，调高
  `max_turns` 就能得到它所声明的轮次。没有配置项变化；既有的 `max_turns`
  取值现在会获得完整预算，因此原先被截断的子智能体 run 可能变长，其上界
  仍由 `subagents.timeout_seconds` 与 `subagents.token_budget` 约束。
  ([#5485])

- **调度器：** 在 SQLite 上同样强制执行全局 `max_concurrent_runs`，此前该上限只在 Postgres 上成立。
  认领排队中的 occurrence 时，会先统计正在执行的行，再把其中一行提升为 `launching`，Postgres 用
  advisory lock 将这两步串行化。而 SQLite 的 deferred 事务直到那条提升用的 UPDATE 才占用 writer，
  因此在不同行上并发认领的调用方——手动触发与轮询重叠，或第二个 Gateway 进程共用同一个数据库
  文件——会读到同一个过期计数并全部通过预算检查，导致实际运行数超过配置的上限。([#5469])
- **sandbox：** AIO 的 `glob` 不再把"恰好填满"的结果报告为截断。其
  `include_dirs` 分支在收集到 `max_results` 个匹配时就立即返回，
  因此一个只有这么多匹配、后面再无匹配的目录列表也会被标记为被截断，
  工具据此告诉模型结果不完整。该分支本就持有整份目录列表，
  现在改为多看一个匹配再判断，与同级的 `include_dirs=False` 分支
  一致，后者一直是按完整列表判断的。这里涉及的只是**过滤后匹配数**上限；
  `parse_remote_search_output` 管的是**原始输出行数**上限，是另一条限制、
  有自己的"多放一行"记账方式，其他 provider 的过滤后匹配数上限未作改动。
  ([#5449])
- **中间件：** 移除工具调用的守卫不再导致 Claude 或 OpenAI Responses 线程之后的每一轮都失败。
  token 预算与循环检测的硬停止、subagent 数量限制的截断以及安全终止抑制只清空了 `tool_calls`，
  却把 provider 自身的工具调用块留在消息 content 中。Anthropic 与 Responses API 会重新发送这些块，
  导致下一次请求带着没有结果的工具调用而被 provider 拒绝；写入 checkpoint 的硬停止消息还会让之后
  每条新消息都失败。现在所有守卫都通过同一个共享 helper 删除对应的 content 块，该 helper 也会保留
  clarification 所保留的 Responses 调用。([#5447])
- **沙箱：** 远程 `glob` 与 `grep` 的输出被截断时，不再报告"没有匹配"。BoxLite、Tenki、E2B 与
  OpenSandbox 会先限制搜索的原始输出行数，再在 Python 中过滤（`node_modules` 等忽略目录、匹配模式或 `glob`
  范围），但只有达到 `max_results` 时才报告 `truncated`。若被截取的行全部被过滤掉，截断位置之后仍有
  真实匹配的搜索会返回空结果且显示为完整。现在搜索会多输出一行以判断是否被截断，`glob` 和 `grep`
  工具对被截断的空结果会说明结果不完整，而不是显示 "No matches found"。([#5427])
- **沙箱：** 当输出用 `:` 连接主机路径（如 `$PATH`、`$PYTHONPATH`）时，主机路径不再暴露给模型。
  匹配的路径会一直延伸到列表末尾，导致同一根目录下之后的条目都未被遮蔽；多余的遮蔽轮次每次
  恰好补回一个条目，因此短列表掩盖了这一泄露。现在遮蔽时匹配的路径在 `:` 处结束。
  挂载目录内指向所有挂载之外的符号链接，在命令输出和 `glob` 结果中改为显示其挂载路径，而不是目标的主机路径。([#5418])
- **沙箱：** BoxLite `grep` 不再忽略 `glob` 的目录部分。此前只比较文件名，`src/*.js`
  会匹配整棵目录树中的所有 `.js` 文件。现在 glob 作用于相对搜索根目录的路径，与 `glob()`
  及其他 provider 的范围一致。([#5419])
- **模型：** 通过 `CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR` 传递 Claude Code OAuth
  token 时，第一个之后的 Claude 模型不再丢失凭据。每个 `ClaudeChatModel` 实例都会重新加载凭据，
  但文件描述符只能读取一次，导致标题、摘要、subagent 模型以及之后的每次运行都没有凭据，并以
  `TypeError: Could not resolve authentication method` 失败。现在 token 在每个进程中只读取一次并复用。([#5411])
- **模型：** 当 `supports_reasoning_effort: true` 的模型同时从 profile 获得
  `reasoning_effort`（顶层、`when_thinking_enabled` 或 `when_thinking_disabled`
  中，或由 `extra_body.thinking` 的关闭路径注入）时，lead agent 不再构建失败。lead
  agent 的常规构建总会转发请求的 effort（即使未设置），导致该参数两次传给 provider 构造函数，抛出
  `TypeError: got multiple values for keyword argument 'reasoning_effort'`。现在请求值
  按每个 agent 的 `model_settings` 方式叠加：替换 profile 顶层的值，未设置时保留该值，
  最终值仍由 thinking 模式相关设置决定。Codex 保留自己的级别校验。([#5403])
- **运行时：** 带 `Idempotency-Key` 的 run 重试在 SQL run 存储上不再返回 500。HTTP
  准入不会传入 `user_id`，SQL 存储会把请求用户写入该行，但进程内的 run 记录仍为
  `None`。同一 key 的重试若落到另一个 Gateway worker，或在已完成的 run 被清理后回到
  同一 worker，就会比较两边的拥有者，把自己的 run 误判为其他用户的并抛错。同一不一致
  还让 HTTP run 被按拥有者过滤的历史读取漏掉，并跳过了 MCP `background_tasks` 投影，
  因此这类 run 的 `values` 事件现在会包含 `background_tasks`。`RunManager` 现在按
  SQL 存储的方式用请求用户补全缺省的拥有者，各存储记录的拥有者保持一致。([#5401])
- **运行时：** 跨 worker 的幂等 run 复用不再让复用方 worker 永久阻塞该线程。此前复用会
  把从存储中读取的行注册为本地 run 记录，但只有拥有该 run 的 worker 才会结束并清理自己的
  记录，因此这份副本会一直停留在准入时的 `pending`/`running` 状态：该 worker 上此线程后续
  所有 `reject` 准入都返回 409，直到重启；读取该 run 时持续返回过期状态；若拥有方崩溃，
  孤儿回收也会跳过这个 run。发往该 worker 的取消请求还会走本地拥有方路径，把拥有方仍在
  运行的行标记为 `interrupted`。现在复用方 worker 返回不注册到本地的 store-only 句柄，
  取消请求也按非拥有方的约定处理。([#5393])
- **Skills：** 切换 skill 启用状态时不再把解析后的密钥写入 `extensions_config.json`。
  此前 Gateway 的 skill 开关与 `DeerFlowClient.update_skill` 通过
  `ExtensionsConfig.from_file()` 读取配置（该方法会把所有 `$VAR` 值替换为环境变量的
  实际值），再把模型整体写回，于是 `"$GITHUB_TOKEN"` 引用会被持久化为明文令牌，未设置
  的变量则被永久写成 `""`。`DeerFlowClient.update_mcp_config` 对 `mcpServers` 以外的
  所有键也存在同样问题。现在这些写入方直接修改磁盘上的原始 JSON，并按运行时的加载方式
  校验候选配置后再写入，占位符与手写结构保持不变；MCP 路由也复用同一个原始读取函数。
  已被旧版本改写过的文件仍保留明文值，请恢复 `$VAR` 引用并轮换已暴露的凭据。([#5357])
- **Gateway：** `disable_clarification` 与 `github_token` 现在与 `non_interactive`
  一样，仅对内部认证的调用方生效。此前这两个键无论调用方身份都会从 `body.context`
  透传，而且不会从被逐字复制进 run config 的自由格式 `body.config` 中清除，因此任何
  会话或 PAT 调用方都能设置它们。其中 `disable_clarification` 影响更大：
  `ClarificationMiddleware` 会把包括 `risk_confirmation` 在内的所有澄清请求替换为
  "无需确认，继续执行"，`SandboxMiddleware` 也把它与 `non_interactive` 视作同一个
  非交互信号。`github_token` 则会进入 `runtime.context`，被 bash 工具导出为
  `GH_TOKEN`/`GITHUB_TOKEN`；若经由 `body.config['configurable']` 夹带，还会被写入
  checkpoint 存储。定时任务、IM 渠道与 GitHub webhook 渠道走内部请求通道，不受影响。
  ([#5338])
- **Artifact：** `PUT /api/threads/{id}/artifacts/{path}` 现在严格限制在
  `/mnt/user-data/outputs` 之内。此前 outputs-only 校验只是对原始路径做字符串前缀
  检查，百分号编码的 `..`（`outputs/%2e%2e/uploads/x.txt`，nginx 原样转发、Starlette
  解码后）可以通过，而路径解析器只把结果限制在 `user-data/` 内，因此调用者能覆盖自己
  线程里的上传文件或 workspace 文件。现在会先折叠 `.`/`..` 段再做前缀检查，并把解析
  后的宿主机路径与解析后的 outputs 根目录再次比对，`outputs/` 内被植入的符号链接同样
  无法把写入重定向到别处。该规则现在收敛为一个共享 helper，IM 渠道的附件投递也走同
  一实现，两处不会再各自漂移。([#5321])
- **网关：** 不再把调用方提供的 `deerflow_trace_id` 持久化到 run 记录上。`body.metadata`
  会同时到达运行中的 run config（run worker 会重新盖章）和 runs API 原样回显的 run 记录，
  此前只覆盖了前者，因此客户端可以让 run 最持久的展示面与同一请求的 `X-Trace-Id` 及日志行
  互相矛盾。现在 id 只在信任边界处盖章一次，`config.context` 也以同样方式封堵，且会话自身
  的 metadata 不再被写入"创建它的那个 run"的 run 作用域 id。([#5119])
- **网关：** 在 `Access-Control-Expose-Headers` 中暴露 `X-Trace-Id`。它不在 CORS 安全列表
  中，因此跨域拆分的浏览器客户端——同样读不到 Gateway 日志的那一方——无法读到本应写进
  bug 报告的关联 id。([#5119])
- **网关：** 未处理异常的 500 响应现在也携带 `X-Trace-Id`。Starlette 的
  `ServerErrorMiddleware` 通过所有用户中间件之外的原始 send 发出这类响应，因此服务器 bug
  的 500——最需要关联 id 的那个响应——成了唯一不带 id 的响应。`TraceMiddleware` 现在会在
  重新抛出异常前自行发送一个携带该 header 的 500；服务端的异常日志不受影响，流中途的失败
  也照旧传播。这一回退响应在 `CORSMiddleware` 之外发出、保持 CORS 不可读，因此跨域拆分的
  浏览器客户端在这个响应上读不到 id——与它所替换的 `ServerErrorMiddleware` 500 一致。
  ([#5119])
- **网关：** 从持久化的请求回显中剔除伪造的 `deerflow_trace_id`。`body.config` 会原样存入
  `runs.kwargs_json` 并由 runs API 返回，因此 `config.metadata` 或 `config.context` 中的
  伪造 id 会在这一处幸存，而其他所有展示面都带着真实 id。`redact_config_secrets` 现在会把
  该键从两个容器中剔除，`build_run_config` 则将 run metadata 合并到副本上，服务器盖章的
  id 不再能写穿回调用方的请求体。([#5119])
- **运行时：** 会话元数据现在仅在 run 通过启动屏障后才切换为 `running`，待取消的
  run 不再短暂呈现 `running` 状态；worker 启动期间客户端可能观察到先前的会话状态
  。([#4450])
- **运行时：** 通过原子化、感知租约的接管（takeover）claim 重新检查孤儿候选 run
  ，使扫描后的成功心跳仍保持 run 活跃，且仅有一个 reconciler 上报恢复。([#4424]
  、[#4434])
- **技能：** `allowed-tools` 只作用于斜杠激活或实际加载的主智能体技能，避免被动
  启用的技能与评测 fixture 从每个 run 中移除 MCP、网络、文件与委派工具。([#4095]
  、[#4098]、[#4192])
- **模型：** 在所有 `BaseChatOpenAI` 子类（`VllmChatModel`、`MindIEChatModel`、`PatchedChatMiMo`
  、`PatchedChatStepFun`、`PatchedChatMiniMax`）上生效 `api_base`，而不只是 `ChatOpenAI`
  / `PatchedChatOpenAI`。此前这五个子类会静默丢弃配置的 endpoint，随后以一个含义
  不明的 `unexpected keyword argument 'api_base'` 让每次请求都失败；它们也未被纳
  入未知配置 key 的告警。两者现在都基于 `issubclass(BaseChatOpenAI)` 判断。([#4146])
- **智能体：** 在 LLM 请求前合并 `SystemMessage`；保证工具运行后仍有可见响应；避
  免在流结束前发起默认的 LLM 标题调用；为省略号预留空间以使本地标题遵守 `max_chars`
  ；并将工具输出尾部前移，使回退截断遵守 `max_chars`。([#3711]、[#4033]、[#3885]
  、[#4052]、[#4017])
- **智能体：** 动态上下文的日期扫描跳过无日期的提醒；从不含 `config.yaml` 的智能
  体目录加载 `SOUL.md`；`update_agent` 的旧版智能体守卫要求存在 `config.yaml`；
  并拒绝空的 `SOUL.md` 更新。([#3685]、[#4136]、[#4166]、[#4219])
- **中间件：** 为循环检测的工具频次计数器加窗口，避免长 run 误触；阻止标题中间件
  流式输出 token；修复“同内容列表耗尽时位置回退误取无关 todo”的问题；在 `_apply`
  、`before_agent`、`_clear_run_state` 与 `_drain_pending_warnings` 之间持有 token
  预算锁；丢弃孤立的 `ToolMessage` 以免严格型 provider 返回 400；净化非法 tool-call
  参数；并在 dangling 修复中从空的 tool-call 名称与畸形 tool-call id 恢复。([#4072]
  、[#3566]、[#3709]、[#3714]、[#4080]、[#4193]、[#4008]、[#4246])
- **子智能体：** 继承 `LoopDetectionMiddleware` 与摘要中间件，使工具循环能被打断
  、步骤能被捕获；将回合预算上限以 `MAX_TURNS_REACHED` 暴露并附带部分结果；在累
  加式 `stop_reason` + `token_budget` 上统一护栏上限；压缩前注入持久上下文；保留
  父 checkpoint 命名空间；在 general-purpose 系统 prompt 中禁用 `task` 工具；flush
  失败时重新缓冲子智能体事件以避免丢失步骤；并修复子智能体 `run_id` 为 `None` 时
  丢失 `loop_capped` 停止原因的问题。([#3931]、[#4009]、[#3949]、[#3980]、[#4040]
  、[#4215]、[#4161]、[#4082]、[#4059])
- **记忆：** 加固对 null / 空值边界情况的处理——跳过仅含空白的事实；在更新、检索
  与剩余三处原始读取中规整 null 的 `confidence` / `source.confidence`；将显式 `null`
  的 `backend_config` 值视为缺省；修复事实无 id 或事实列表为空时的 `KeyError` /
  `UnboundLocalError`；停止防抖更新队列的忙等（busy-spin）；并在优雅关闭时刷写记
  忆队列以防丢失。([#3719]、[#4074]、[#4076]、[#4034]、[#4217]、[#3993]、[#3992]
  、[#4073]、[#4181])
- **运行：** 关闭 run 原子性中的多 worker 归属缺口；在租约续期于截止期前无法确认
  时令本地执行快速失败，并在 peer 接管后对迟到的完成写入加围栏；多 worker 下将 cancel
  降级为租约接管；让 `create_thread` 在插入竞态时仍幂等；从运行时上下文读取 `stop_reason`
  ；并将 run 时长持久化到 checkpoint 以供历史读取。([#4003]、[#4064]、[#4414]、[#3800]
  、[#4188]、[#4118]、[#4431])
- **运行时：** 序列化 SQLite event-store 写入，避免按会话的序列号冲突；在 journal
  中跳过隐藏的人类消息；并去掉 `_merge_stream_text` 中静默丢弃 delta 的行为。([#4077]
  、[#3698]、[#4085])
- **网关：** 按真实 `event_type` 关联会话消息反馈；把 artifact 服务、gateway 上
  传与 Discord 渠道中的阻塞文件 IO 移出事件循环；限制上传文件的上下文清单；并实
  时追踪畸形的 Redis 重连 id。([#3651]、[#3551]、[#3935]、[#3927]、[#3917]、[#4012])
- **上传：** 在写入前先占位转换后的 Markdown 配套文件名，使同词干（stem）的两个
  可转换上传（或一个可转换上传加一个同词干 `.md` 上传）不再在同一请求内静默互相
  覆盖。`uploads.auto_convert_documents` 开启时，配套 `.md` 会得到唯一名称（如 `a_1.md`
  ）；`POST /threads/{id}/uploads` 与 `DeerFlowClient.upload_files` 都会在 `markdown_file`
  中返回实际文件名。([#4288])
- **配置：** 将为 null 的对象型配置节规整为默认值；在 store 与 sync checkpointer
  中遵循统一数据库配置；并让旧版 DB 回填在已存在的表上补建缺失的 `Index` 对象。([#3573]
  、[#3904]、[#3994]、[#4090])
- **模型：** 将 `stream_chunk_timeout` 默认值应用到所有 `BaseChatOpenAI` 子类；
  并为 `ChatOpenAI` 把 `api_base` 规范化为 `base_url`，遇到未知配置 key 时给出告
  警。([#4102]、[#3790])
- **MCP：** 按 server 隔离工具发现失败；同步 session-pool 单例的生命周期；按配置
  内容 + 路径（而非仅更新的 mtime）失效工具缓存；在加载时校验 MCP 工具名，使延迟
  prompt 保持惰性；并按来源 server 路由工具，而非按名称前缀。([#3772]、[#3797]、
  [#4124]、[#4154]、[#3812])
- **技能：** 斜杠技能每个 run 仅激活一次，而非每次模型调用都激活；补齐技能安装安
  全扫描的覆盖缺口；在评审 CI 中识别被完全删除的技能包，并在 SkillScan 中把剩余
  的 `requests` / `httpx` 方法识别为网络出口；在无参 skills prompt 段落复用已解
  析的 app 配置；并支持不重启 Gateway 即可重新加载已挂载技能。([#4103]、[#3924]
  、[#4169]、[#4130]、[#4160]、[#4264])
- **沙箱：** 为反向路径翻译与输出脱敏正则加上段边界；在 `read_file` / `str_replace`
  中处理单边行范围与空文件；对齐 AIO bash 工作目录；在 Windows 的反向 resolve 包
  含性检查中使用 `os.sep`；在 bash 命令中规范化 Windows 反斜杠路径；阻止 `glob`
  / `grep` / `ls` 暴露被禁用技能的文件；并在沙箱审计中允许合法的 heredoc 命令。([#4035]
  、[#4053]、[#4078]、[#4079]、[#4051]、[#4058]、[#3869]、[#4096]、[#3786])
- **沙箱：** 同步沙箱 provider 单例的生命周期（含并发回归测试），并让 provisioner
  中的 k8s 调用不阻塞事件循环。([#3730]、[#3941])
- **沙箱：** 将沙箱 artifact 挂载与渠道用户对齐；修复非 root / NFS 主机上的本地
  开发（`make dev`）；停止时回收 macOS 上的 nginx 进程；并修复 Docker 中生产环境
  Postgres 的 UV-extras 检测。([#3729]、[#3590]、[#3828]、[#3897])
- **渠道：** 在解析渠道 provider 配置前先校验 provider；对 GitHub webhook 重投递
  去重，并丢弃冗余的 GitHub review-comment webhook 扇出；把斜杠技能白名单检查限
  定在 run 的 owner 作用域；将飞书文件消息批量到一个会话，并以 bot @mention 前缀
  分发飞书群命令；在 `/connect` 绑定码前接受前导 @mention，且不把裸 `connect` 当
  作绑定命令；阻止飞书创建会话话题并限流卡片更新；让 UI 运行时渠道配置优先于 `config.yaml`
  ；修复 `bot_login` / `mention_login` 仅含空白时 `require_mention` 的门控；防护
  企业微信中为 null 的引用字段；并将入站去重按聊天作用域的工作区建立 key，使 Telegram
  、飞书、微信与钉钉在默认（未绑定）配置下不再因重投递重复执行智能体，遇到瞬时失
  败时释放去重 key 以便重投递仍可恢复。([#4100]、[#4104]、[#4131]、[#4129]、[#3753]
  、[#4229]、[#4222]、[#4251]、[#3810]、[#3674]、[#4055]、[#4069]、[#4287])
- **前端：** 摘要过程中保留消息与持久上下文；流式期间保留 artifact 并稳定 artifact
  路径；解析相对 artifact 图片路径；在 header 下拉中保留已展示的 artifact；保持
  孤立的工具消息可见；工具步骤期间展示助手文本；客户端导航时重置新会话；防止并发
  提交导致流被取消；修复过期 run 的重连与取消处理；修复聊天公式渲染、单波浪线 markdown
  、双重 reasoning 渲染、UTF-16 markdown 二进制分类与 Streamdown 中的 `<memory>`
  标签；让最近会话行整体可点击；上传前校验附件上限并修复消息复制中上传文件元数据
  ；修复移动端工作区与可访问性阻塞、卡片工具消息 bug 以及侧边聊天工具栏 / 面板按
  钮行为；拦截未解析的建议模板占位符；刷新通知权限；仅对已完成回合显示分支操作；
  在自定义智能体聊天中启用重新生成；并为被中断的首回合 run 生成兜底标题。([#3826]
  、[#3791]、[#4094]、[#4038]、[#3854]、[#3880]、[#4114]、[#3673]、[#3878]、[#3908]
  、[#3557]、[#4245]、[#3870]、[#3966]、[#4209]、[#3733]、[#3900]、[#3944]、[#3740]
  、[#3976]、[#3959]、[#3961]、[#3764]、[#3768]、[#4147]、[#3967]、[#3874]、[#3644])
- **TUI：** `/quit` 退出前先中断活动 run。([#4235])
- **harness：** 当大纲标题数恰好等于 `MAX_OUTLINE_ENTRIES` 时不再误判为被截断。([#3856])
- **追踪：** 把 Langfuse trace 元数据附加到目标评估器。([#4202])
- **上下文：** 修复 context-compress 的 bug。([#4065])
- **ThreadData：** 修复 `runtime.context` 为 `None` 时的 `AttributeError`。([#3989])
- **goal：** 修复 stand-down 期间 `continuation_count` 被重复递增的问题。([#4199])
- **熔断器：** 修复半开探测不可重试后熔断器卡死的问题。([#3991])
- **GitHub：** `allow_authors` 登录名改为大小写不敏感匹配。([#4218])
- **社区工具：** `image_search` 现在返回全分辨率图片 URL。([#3990])
- **技能：** 把技能历史接口中的阻塞文件 IO 移出事件循环。([#3563])
- **技能：** SkillScan 不再把惰性求值的 PEP 695 类型别名误判为网络出口。([#4315])
- **skills：** 技能压缩包的解压现在也按成员数量设限，而非只按未压缩大小。
  `safe_extract_skill_archive()` 是每次 `.skill` 安装都会经过的常开路径；它限
  制了
  未压缩字节总量以防御按大小计的 zip 炸弹，却没有成员数量上限，
  因此一个装有数万条微小条目的压缩包可以被顺利解出。
  `scan_archive_preflight()` 早已把条目数限制在 4096，但只会在可选的
  `skill_scan.enabled` 开关开启时运行，默认路径因此没有上限。现在解压会无条件
  执行同样的 4096 成员上限，直接抛出 `ValueError`；在启用了 SkillScan
  的情况下，结构化的 `package-too-many-members` 命中仍会优先呈现。
  ([#4241])

- **追踪：** 从运行时上下文解析 Langfuse trace 的用户。([#3794])
- **护栏：** 将内部 owner 归因透传到护栏上下文。([#3839])
- **子智能体：** 子智能体上限与 `MIN_SUBAGENT_LIMIT` 保持一致地限幅。([#4081])
- **子智能体：** 加载按用户作用域的技能。([#4356])
- **MCP：** 按 server 的 OAuth 预热改为失败即软降级，并持久化轮换后的 refresh token
  。([#4084])
- **MCP：** 忽略畸形的类路径文本。([#4456])
- **认证：** 邮箱账号改为大小写不敏感解析。([#4101])
- **认证：** 从 setup-status 超时中恢复。([#4371])
- **调度器：** 修复一个调度竞态，该竞态可能为同一个定时任务启动两个 run。([#4105])
- **渠道：** 缓冲并在 busy run 期间排空被排队的 GitHub 评论。([#4133])
- **渠道：** 在转换为 mrkdwn 前先转义 Slack 保留字符。([#4197])
- **渠道：** 飞书卡片 / reaction SDK 调用上检查 `response.success()`。([#4234])
- **渠道：** 丢弃不携带会话身份的入站钉钉消息。([#4316])
- **渠道：** 支持接收入站 Telegram 附件。([#4392])
- **记忆：** 合并后的事实从其来源继承 `expected_valid_days`。([#4225])
- **配置：** `_memory_config` 与 AppConfig 自动重载保持同步。([#4208])
- **Postgres：** 用 `pool_recycle` 与 `command_timeout` 加固异步引擎，消除陈旧连
  接导致的 504。([#4230])
- **harness：** 为 `invoke_acp_agent` 增加超时，避免无限挂起。([#4238])
- **社区工具：** 在 `web_fetch`（Browserless）中暴露目标页的错误状态。([#4239])
- **沙箱：** 放宽 BoxLite / AIO 的租户哈希范围，并在回收时校验身份。([#4171])
- **沙箱：** `str_replace` 在任意文件上遇到空 `old_str` 时改为无操作。([#4256])
- **沙箱：** 序列化 E2B 的释放状态转换。([#4355])
- **沙箱：** 限制 E2B 输出同步的资源占用。([#4364])
- **沙箱：** 在 `after_agent` 中解包被 `Overwrite` 包裹的沙箱状态。([#4381])
- **沙箱：** 本地 AIO 流量绕过代理。([#4444])
- **模型：** 暴露因长度截断的模型响应，而非直接丢弃。([#4309])
- **流式：** 保持大文件生成过程的响应性。([#4354])
- **流式：** 把自定义事件暴露给 `astream_events`。([#4403])
- **流式：** 对回放历史中的缺口发出信号。([#4426])
- **摘要：** 使用 run 模型进行摘要，摘要 provider 失败时回退。([#4361])
- **运行时：** 模型调用后移除临时的图片上下文。([#4267])
- **运行时：** 阻止子图流式帧冒充根帧。([#4407])
- **运行时：** 拒绝不支持的 run 选项与流模式。([#4430])
- **运行时：** 序列化 checkpoint 写入与活动 run、线性化 delta 模式的 checkpoint
  恢复，并接受 SDK 默认的 `stream_resumable=false`，以避免恢复竞态。([#4437]、[#4460]
  、[#4468])
- **checkpoint：** 解包对空 channel 的 `Overwrite` 首次写入。([#4383])
- **nginx：** 允许超长聊天 prompt 通过 `/api/langgraph/`，不再直接返回 500。([#4277])
- **网关：** 当 header 已设置时，优先使用 `X-Trace-Id` 而非 `metadata.deerflow_trace_id`
  。([#4283])
- **网关：** 为分支补种 run-events，使继承的历史在分叉后仍然保留。([#4385])
- **网关：** 分支历史补种的 run id 按继承的回合作用域划分。([#4459])
- **前端：** 加固 artifact 与 markdown 渲染。([#4117])
- **前端：** 工作区变更评审中，把“符号链接替换文件”与“删除”区分开。([#4170])
- **前端：** 把工作区变更文本缓存生命周期中的阻塞文件 IO 移出事件循环。([#4268])
- **前端：** 对 artifact URL 的路径段进行编码。([#4278])
- **前端：** 厘清 run 时长的展示。([#4348])
- **前端：** 在分支会话中保留重新生成状态。([#4358])
- **前端：** reasoning-effort 未设置时默认展示为 Medium。([#4373])
- **前端：** 剥离并解析 `<current_uploads>` 上传上下文标签。([#4402])
- **前端：** 保持前导的孤立工具消息可见。([#4408])
- **前端：** 刷新后保持已完成子任务卡片的稳定。([#4432])
- **前端：** 通过 inline style 应用消息图片的 `maxWidth`。([#4446])
- **前端：** 恢复 artifact 与侧边面板的可调整大小。([#4469])
- **前端：** 允许非 localhost 主机访问 dev-server。([#4471])
- **内容安全：** 回填空的内容过滤响应，避免污染会话。([#4394])
- **工具：** 从 `list_uploaded_files` 的 schema 中排除注入的 runtime。([#4376])
- **Artifact：** 显式加载完整文件时限定在来源会话内，使其他会话中同路径 artifact
  仍保持 1 MiB 预览。([#4634])
- **沙箱：** `SandboxAuditMiddleware` 改为按命令替换所处位置判断风险：普通输出捕获
  不再误拦，而命令位置、解释器代码参数、`eval`/`source`、process substitution 与
  here-string 中执行下载内容仍会阻止；heredoc 正文继续按数据处理。([#4611]、[#4623])
- **MCP：** 设置页的启停只校验目标 server；允许禁用已不合规目标但拒绝重新启用，
  支持规范中的 `transport` 别名、展示后端校验详情，并以原子方式更新共享配置。([#4574]、[#4577])
- **MCP：** 用按 server 的 `session_init_timeout`（默认 60 秒，`null` 可关闭）限制工具
  发现与持久 stdio session 初始化，避免挂起 server 阻塞智能体装配或 Gateway 事件循环。([#4657])
- **运行时：** `.tool-results` 等超大工具输出外置目录不再计入工作区变更和产物检测，
  仅外置工具输出的 run 不会再被投递校验误判失败。([#4657])
- **前端：** 回合仍在流式输出时隐藏旧的后续建议。([#3396])
- **前端：** 修复流式渲染抖动：不重复播放逐字动画、稳定步骤文本和消息顺序，并保持
  reasoning 位于答案上方。([#4266]、[#4510]、[#4513]、[#4578])
- **前端：** 聊天路由中的 thread id 现在会编码，特殊字符不再破坏导航。([#4302])
- **前端：** 从 React children 正确渲染引用链接。([#4486])
- **前端：** 本地化会话导出失败消息。([#4493])
- **前端：** 拖拽折叠面板时同步侧边面板状态。([#4556])
- **前端：** 每个 run 只渲染一张工作区变更卡片。([#4559])
- **前端：** 活动 artifact 发生变化时刷新其内容。([#4584])
- **网关：** 拒绝 API 请求中的非正读取上限。([#4284])
- **网关：** 解析 thread id 时兼容为 null 的 `config.configurable`。([#4301])
- **网关：** 统一各 API 路由的 thread id 校验。([#4589])
- **网关：** 合并并发的会话元数据更新，避免相互静默覆盖。([#4489])
- **网关：** 向跨域客户端暴露 run 元数据响应 header，使分离部署的前端能及时获知新 run id。([#4535])
- **网关：** 从稳定 checkpoint 执行“编辑并重跑”，确保编辑后的 prompt 真正运行，
  并在重跑后保留手动标题。([#4534]、[#4539])
- **运行时：** 可从任意存活 Gateway worker 取消 run，停止按钮不再依赖请求路由。([#4500])
- **运行时：** interrupt 或 rollback admission 中途取消时关闭替代 run，避免留下不可见的活动 run。([#4472])
- **运行时：** 重新生成响应时保留当前标题，并支持最近一次尚未写入 checkpoint 的中断响应。([#4480]、[#4524])
- **智能体：** 将 404 等 `web_fetch` 错误页识别为错误证据，使重试和停滞保护能够响应。([#4314])
- **智能体：** 规范化澄清选项时兼容 XML-to-dict 形态。([#4527])
- **子智能体：** 委派执行使用隔离 callback 与惰性技能激活，修复跨事件循环错误及被动
  技能移除 `write_file` 等基础工具的问题。([#4497])
- **沙箱：** 初始化沙箱时兼容被 `Overwrite` 包裹的状态。([#4429])
- **沙箱：** 安全协调 E2B 沙箱：选择首个健康候选、按用户与会话采纳规范实例、延后
  处理 peer 的活动副本，并在宽限期后回收孤儿。([#4443])
- **沙箱：** 销毁 readiness 失败的沙箱前先取得所有权，避免 peer 采纳后误杀活动回合。([#4505])
- **沙箱：** `grep` 支持搜索单个文件。([#4512])
- **沙箱：** 使用 Redis 所有权时在部署范围内强制 E2B 容量上限。([#4575])
- **技能：** 斜杠调用可从托管 integrations 根目录激活集成技能。([#4570])
- **技能：** 更新技能时把阻塞文件 IO 移出事件循环，并序列化并发写入。([#3565])
- **MCP：** 忽略过大的类路径文本。([#4582])
- **记忆：** 在创建临界区拒绝重复事实，按条目边界截断 mem0 注入上下文，并阻止
  “仅检查”等任务级指令进入长期记忆。([#4599]、[#4600]、[#4604])
- **调度器：** 启动成功后的记账若失败，仍保留 run slot 与 run id，防止后续重复启动。([#4504])
- **配置：** 被删除的 extensions 配置文件按不存在处理，工具与技能配置解析仍可继续。([#4275])
- **配置：** 为异步 ORM engine 规范化 `postgres://` 短 scheme。([#4293])
- **控制台：** 模型定价混用货币时禁用成本汇总，避免输出无意义总额。([#4564])
- **Browserless：** 接受 `timeout` 配置键并加固类型转换。([#4519])
- **Docker：** 仅在浏览器请求升级时发送 `Connection: upgrade`，修复远程访问 Docker
  dev stack 时登录页循环刷新。([#4250])
- **运行时：** JSONL 批量事件按 run 分组写入，避免跨多个 run 的批次全落入首个文件。([#4938])
- **运行时：** 恢复独立 LangGraph Studio 兼容：图入口、文件式 app、系统助手发现与
  `langgraph dev` 工作流重新可用。([#4760]、[#4838])
- **网关：** 只在 `/messages/page` 中把 `turn_duration` 标到 run 的最后一条 AI 消息。([#4755])
- **网关：** 跨越 event 分页上限仍保持精确历史归因，旧 AI 消息不再归到后续 run。([#4953])
- **网关：** MCP task worker 停止时以 HTTP 503 拒绝取消请求。([#4963])
- **中间件：** 修复动态上下文目标、列表字符串净化、重复无效工具占位符，以及摘要误
  压缩当前用户请求等四个上下文问题。([#4667]、[#4668]、[#4693]、[#4882])
- **中间件：** 恢复向模型说明 `write_todos` 工具的系统 prompt 注入。([#4735])
- **智能体：** SQL agent-store 签名改为内容敏感，时间戳复用时注册表也不会继续提供旧路由。([#4709])
- **工具：** 使用运行时用户解析待展示文件，避免有效 artifact 被误判在 outputs 外。([#4677])
- **工具：** 强引用延迟子智能体清理任务，防止 GC 销毁待执行清理并泄漏记录与锁。([#4928])
- **子智能体：** 每个后台执行使用服务端 execution ID，复用 provider tool-call ID 的
  并发 run 不再覆盖、轮询或取消彼此状态。([#4758])
- **Harness：** 把 ACP workspace 创建与 MCP 配置加载移出事件循环。([#4965])
- **MCP：** 收到 task snapshot 时拒绝非有限 `poll_after_seconds`。([#4750])
- **MCP：** OAuth token 交换中以配置的 `grant_type` 为准，`extra_token_params` 不再能
  静默切换 flow。([#4860])
- **runtime：** 缓慢或卡死的 stdio MCP server 不再拖住整个 Gateway。智能体装配
  此前在事件循环上同步装配 MCP 工具，因此等待一次进行中的 MCP
  初始化会阻塞所有其他请求的 SSE 投递、run 取消与定时器，
  而不只是阻塞那个正在等待自己工具的调用方。
  现在每个异步入口点都会把工具装配派发到工作线程：`task_tool` 中的子智能
  体生成路径、用于持久批处理的 `SubagentBatchService._execute_item`、
  `run_agent` 的 agent 工厂（它覆盖了 lead-agent 装配中两处
  `get_available_tools` 调用点），以及 checkpoint state-accessor 的构建——
  其冷缓存读取现在在工作线程中承担 MCP 初始化的等待，而不再停住事件循环。这四
  处卸载共用同一个有界专用池（`utils/assembly_io.py` 中的
  `run_assembly()`，8 个 worker，可用 `DEER_FLOW_ASSEMBLY_WORKERS`
  覆盖），而非事件循环的默认执行器，因此一个为等待完整 MCP 超时而停住的
  worker 无法把其他所有 `to_thread`
  调用方排到自己身后；contextvars
  会跨这次跳转复制，扩展的 build-context 快照因此仍能传播，
  而当等待中的装配数超过 worker 数时会以限流的警告记录下来。由于装配
  现在可能被长时间挂起，持久批处理会在启动前立即重新检查其条目的持久状态，
  因此在装配期间被取消的批处理不会再发起模型调用。
  ([#5217], [#5224])

- **agents：** `LoopDetectionMiddleware` 不再把一个轮次的预算消耗在另一个轮次的
  合法工作上。它此前只用 `thread_id` 界定相同调用哈希与按工具频率窗口
  的作用域，因此一个跨轮次复用的已编译智能体——`DeerFlowClient`
  会保留图并为每个轮次分配新的 `run_id`——
  会把先前轮次的普通调用计入后一个轮次的限额，在默认的相同调用阈值下，
  第三个独立轮次就产生一次虚假的循环警告，第五个轮次则被剥掉一次合法的工具
  调用。状态现在按 `(thread_id, run_id)` 界定作用域，同一个 run 内多次进入图
  时证据仍会累积（包括隐藏的 goal 延续），并发兄弟 run 则各自拥有独立的警
  告队列。LRU 淘汰会丢弃整个 run 作用域，`reset(thread_id)` 仍会清除该线程
  拥有的每个作用域，阈值以及警告/硬停止行为均未改变。
  ([#5344])

- **agents：** 现在，一个 run 的 `token_budget.max_tokens` 上限在活跃
  `/goal` 的各次隐藏延续中同样成立。worker 会在同一个 `run_id` 下重新进入图，
  而中间件此前会在 `after_agent` 中清空该 run 的用量，
  再把所有既有消息标记为已见，因此每次延续都从零开始计数：
  在 `max_tokens: 10000` 下，一个在 12k 处触发硬停止的轮次
  之后跟着一次继续调用工具的延续，run 一边上报 `stop_reason: token_capped`，
  一边花掉了 20k 令牌，并在达到上限后又执行了两次工具调用。
  现在用量与警告状态能够在相同 `run_id` 的多次进入图中存活下来，
  循环检测早已如此；而之后的一次用户 run 仍会拿到全新的 `run_id`
  和全新的预算。达到上限后，延续仍会先做一次模型调用，
  然后其工具调用才会被剥离。
  ([#5410])

- **middleware：** 人工输入卡片的回复现在会被识别为用户的当前请求。
  卡片答案以隐藏的 `HumanMessage` 形式到达，其中携带有效的
  `human_input_response`，而轮次检测辅助函数使用的是
  `is_real_user_message`，它会无差别地拒绝每条隐藏消息，没有任何豁免——
  因此由卡片回复启动的 run 会把较早的可见请求当作"当前"请求，而答案本身
  却被视为框架注入。在摘要中，当前请求的挽救逻辑因此锁在了那条过期的消息
  上：压缩之后模型看到的是原封不动的原始请求，
  而用户的地区与年份约束只存在于摘要里。在 `McpRoutingMiddleware`
  中，只出现在卡片答案里的路由关键词匹配不到任何东西，
  于是被推迟的 MCP 工具永远不会被自动提升，模型只能手动调用
  `tool_search`——同样的答案若以可见消息发送就能完成提升，
  可见行为只取决于答案的传输方式。现在两处都改用
  `is_genuine_user_message`，它跳过隐藏消息，除非其携带有效的
  `human_input_response`；没有该字段的隐藏消息仍会被跳过。
  ([#5416], [#5426])

- **goal：** 一个已达到 token 上限的 run 所满足的目标，
  其后不再跟着一次毫无意义的延续。既然延续现在共享该 run 的 token 预算，
  硬停止后排入队列的延续只会做一次模型调用，随后其工具调用便被剥离，
  因此无法取得任何进展——然而 worker 仍然会把它排入队列，
  每次都付出一次评估器调用和一次模型调用的代价，
  直到延续上限或无进展上限终止该目标为止。`run_agent` 现在会把 run 的
  `stop_reason` 传入目标延续的准备流程，当它是 `token_capped` 时，目标会以
  `stand_down_reason: "token_capped"` 退场，而不是再排入一次延续。
  评估器仍会先运行，因此已达到上限的 run 确实满足了的目标仍会被清除，其他
  `stop_reason` 的行为与之前相同。
  ([#5424])

- **agents：** 被重试的模型调用不再会丢掉守护中间件早已为它排入的警告。
  `LoopDetectionMiddleware`、`TokenBudgetMiddleware` 和
  `ToolProgressMiddleware` 会在 `wrap_model_call` 中、调用 handler
  之前取空各自已排队的警告或提示；由于 `LLMErrorHandlingMiddleware`
  包裹着它们并通过再次调用自己的 handler 来重试，
  第二次尝试是在队列为空的情况下运行的，而那条警告早已被
  标记为已发送。一个在某次工具调用上循环、并在携带该警告的请求上因 503 失败一次
  的模型从未看到这条警告，径直跑到了强制停止。现在这三者都会在 handler
  抛出时把取出的警告重新放回队列头部，从而让重试拿到它们；
  成功调用的行为不变，每个 run 的上限仍然生效，
  而若 run 在没有再次模型调用的情况下结束，警告仍会在 `after_agent`
  处被丢弃。
  ([#5433])

- **agents：** token 预算对没有 `run_id` 的 run 重新生效——包括 LangGraph
  Server、`langgraph dev` 以及直接调用 `create_deerflow_agent` 的调用方。
  两处缺陷都源于那个 runtime 局部的回退键。子智能体的硬停止被存在 id
  字符串下，却用 `consume_stop_reason(None)` 读回，因为 `SubagentExecutor`
  会传播父级的 `run_id` 而父级没有，于是被 token 上限截断的子智能体向父级
  报告的是干净的 `Task Succeeded`，而不是上限截断失败。此外，LangGraph
  会给每个节点各自的 `Runtime` 包装器，因此 `id(runtime)` 在 `after_model`、
  下一次 `wrap_model_call` 与 `before_agent` 之间各不相同：
  排队的预算警告从未被投递，`after_model` 错过了 `before_agent`
  的基线而把线程里的每条 `AIMessage` 都计入，
  同一线程上的第二次调用还被计入了第一次调用的令牌。现在，context
  中没有非空字符串 `run_id` 的调用会改用 LangGraph 按 run 作用域的
  `Runtime.control` 对象作为键，也就是循环检测使用的同一个锚点；
  而停止原因会严格按给定的 context `run_id`
  存储，包括 `None`。
  ([#5436])

- **agents：** 取消 `read_file` 或 `write_file` 调用不再会让 read-before-write
  门的锁被搁置或提前释放。`asyncio.to_thread()` 的取消只会取消 asyncio
  的等待者，不会取消已在运行的 worker，因此一次取消可能让已排队的
  `threading.Lock.acquire()` 一直挂起，或者在跨线程探测仍在运行时就把门释放掉。
  现在派发出去的门操作会在取消传播之前先在 `asyncio.shield()` 之下排空，第一个
  `CancelledError` 会被保留并在重复取消时重新抛出（包括被排空的那个
  worker 任务自身被取消的情况），取消之后才成功的锁会恰好释放一次，
  而同路径的门会一直被持有到写入检查与读取标记工作完成。
  ([#5395])

- **agents：** `create_deerflow_agent` 的三项功能现在名副其实。工厂图此前是在
  没有
  `DurableContextMiddleware` 的情况下构建的，
  而正是它写入 `delegations` 账本——因此 `SubagentLimitMiddleware`
  始终把此前的委派数计为零，只有 per-response 上限生效——也正是唯一会把
  `summary_text` 放回模型请求的东西，
  因此第一次压缩之后模型只看到保留的尾部，摘要就此丢失。另外，
  `RuntimeFeatures(token_budget=True)` 构建的 `TokenBudgetConfig()`
  其 `enabled` 默认为 `false`，于是每个钩子都提前返回，既没有警告，
  也没有硬停止，更没有 `token_capped`。现在
  `_assemble_from_features` 总会按 lead-agent 链的同一位置添加
  `DurableContextMiddleware`，工厂的模型请求会在图含有摘要、委派或
  已加载技能文件时携带隐藏的 durable-context 块，而
  `token_budget=True` 会构建 `TokenBudgetConfig(enabled=True)`。
  ([#5488])

- **subagents：** 子智能体的验收检查在 Windows 上不再让越界命令算作证据。
  `_cd_target_in_scope()` 此前用宿主机平台的路径模块来规范化 bash `cd` 目标，
  因此
  在 Windows 上一个绝对 POSIX 路径或 `..` 逃逸
  可能被判为安全的相对目标，一次在受检范围之外运行的测试就能满足某项验收标准。
  现在 bash 目标与配置的根路径在任何宿主机上都按 POSIX 语义规范化，带盘符的
  Windows 路径会被识别并做大小写不敏感的比较，
  而盘符或目录不匹配时会失败关闭。
  ([#5162])

- **sandbox：** 一旦并发子智能体数量超过 AIO 镜像的 shell 会话上限，并发子智能
  体就会停止工作。每个并发子智能体都会获得自己的持久化 scoped shell，但 AIO
  镜像把 `MAX_SHELL_SESSIONS` 限制为 10，因此第十一个 shell 会在 DeerFlow
  仍持有其 scoped id 的情况下淘汰掉最旧的空闲会话——该子智能体的下一条命令随即以
  `404 Session not found` 失败，而在不提高容量的情况下重建会话只会淘汰另一个
  子智能体并丢失其 shell 状态。新的本地容器现在会把
  `subagent_runtime.max_running + 1`（多出的那个槽位给 lead shell 留出空间）
  作为 `MAX_SHELL_SESSIONS`，provisioner 模式会把同一个值转发给 sandbox Pod，
  而显式设置的、低于所需容量的 `sandbox.environment.MAX_SHELL_SESSIONS`
  现在会在 provider 启动时报错并列出两个数值。如果 scoped 会话仍然丢失
  （因超时或外部清理），DeerFlow 会重建它一次，且仅针对结构化的
  `404 Session not found` 响应。([#5178])

- **view-image：** `view_image` 不再为远程沙箱图片提供过期或缺失的图片。
  它此前把 `/mnt/user-data/...` 解析为 Gateway 宿主机路径，
  因此字节只有在同步之后才可用，而宿主机上较旧的副本可能顶替当前的图片。
  现在只要存在活跃的沙箱，字节就从当前的活跃沙箱读取，
  不会仅仅因为存在持久化的沙箱 ID 就去获取一个替代沙箱；轻量的
  来源信息——精确的 SHA-256 加上源沙箱 ID——会记录在 `viewed_images` 中，而不是
  把图片字节或 base64 写入 checkpoint。报告图片缺失的替代沙箱只有在与记录的大小
  和 SHA-256 都相符时才会回退到同步后的宿主机副本，因此大小相同的过期内容会被
  拒绝；缺失文件的判定对 provider 中立，依据显式的 `__cause__` 链，
  并有意忽略隐式的异常上下文。异步工具调用与模型注入现在会通过
  `run_sync_lifecycle_operation()` 执行阻塞式的沙箱读取，因此取消操作无法在读取
  排空之前拆除沙箱租约清理。
  ([#5306])

- **subagents：** 子智能体在自己的上下文被压缩之后仍保留自己的指令。执行器以
  `system_prompt=None` 构建 agent，并把拼装好的提示作为第一条消息放进
  state，因此其中承载着角色提示、`<report_contract>` 引用规则、验收标准
  说明、技能索引，以及被推迟的 MCP 工具和路由提示——而压缩是按索引裁剪的，
  索引 0 永远落在被摘要掉的部分里。第一次压缩之后的每一次模型调用都是在
  完全没有系统提示的情况下进行的，而摘要也替代不了它，因为它是以隐藏数据
  注入的，权限契约明确告诉模型不要遵从它。现在动态上下文保留会一并挽救
  `SystemMessage`，以及带标签的提醒和最新的用户消息，并保持它们的顺序，
  使提示仍排在最前、且不会被送进摘要器；当提示加上当前请求就是剩下的全部
  内容时，直接跳过压缩，而不是把提示摘要掉。lead agent 不受影响——它的提示
  是请求的 system message，而不是 state 里的一条消息。([#5454])

- **subagents：** 被反复取消的子智能体不再永久占用自己的执行槽位。
  `SubagentExecutionCapacity.slot()` 会在让出之前递增进程级运行计数，
  并在异步上下文管理器的 `finally` 中释放它；但第二次 `Task.cancel()`
  若在释放等待容量锁时到达，就会打断这次清理：任务以取消状态退出，
  而 `_running` 仍处于递增状态。在 `max_running=1` 下，之后每个原生子智能
  体都会排队直到超时或被拒绝，尽管当时并没有任何东西在运行，违反了文档记载
  的不变量——取消与超时会释放队列与槽位归属。现在最后一次释放在自己的任务
  中运行，不受调用方取消的影响，并在取消传播出去之前跨反复取消完成排空。
  ([#5477])

- **worker：** 被委派的子智能体出错不再导致父 run 失败。当子智能体的模型
  调用在重试后仍以错误结束时，执行器报告 `task_failed`，lead agent 仍然
  作答，但 worker 还在根级 `task_running` 自定义事件里看到了
  `deerflow_error_fallback` 标记——每一个都携带一条带 `additional_kwargs`
  的子智能体消息——并据此把父 run 标记为 `error`，错误文本取自子智能体。
  目标延续随之停止，而一次编辑并重跑把线程回滚，丢弃了编辑后的问题和新的
  回答。自定义帧不再参与父级的错误回退检测，而 lead 自身的错误回退仍通过
  `values`、`messages` 和 `updates` 帧送达；现在 lead 完成时父 run 以
  `success` 结束。([#5407])

- **sandbox：** 规范化掩码输出尾部的分隔符，使虚拟路径在 Windows 宿主机上也
  按 POSIX 风格拼写。两个输出掩码器都在输出的正斜杠规范化副本中搜索宿主机
  基路径，却从原始文本里切出匹配到的尾部，因此嵌套的反斜杠得以存活进拼接
  结果，`glob` 结果与被掩码的技能读取会以混合拼写返回，例如
  `/mnt/user-data/workspace/pkg\util.py`。深度为 1 的尾部恰好能干净拼接，
  这正是 Linux CI 从未发现它的原因；现在两处拼接点都会在把尾部接到虚拟
  前缀之前先规范化它。([#5247])

- **sandbox：** 反向解析 Windows 宿主机路径的正斜杠拼写。正向解析以 `/`
  拼写已解析的路径，因为反斜杠会破坏 `\U` 这类 bash 转义序列，但把输出中的
  宿主机路径映射回其 `/mnt/...` 形式的反向扫描器仍把匹配锚定在原生的反
  斜杠基路径上——因此每个在命令输出或智能体写入的文件中回来的正向解析路径
  都无法匹配，把原始宿主机路径、真实用户名和完整目录树泄露给了模型，而不是
  智能体本应引用的容器路径。现在扫描器的匹配与分隔符无关，与沙箱工具早已
  采用的同一份契约一致；在两种拼写重合的 POSIX 宿主机上不受影响。([#5373])

- **sandbox：** 远程 `list_dir` 不再把失败报告为空目录。在缺失路径上执行
  `find ... 2>/dev/null` 只产生空的 stdout，而客户端错误被当作 `[]` 吞掉，
  于是 `ls` 告诉智能体该目录是 `(empty)`——一个已死的沙箱、一个已关闭的
  客户端和一个不存在的路径看上去都像一棵可写的空树，让智能体覆盖已有文件
  或跳过恢复。AIO、E2B、BoxLite、OpenSandbox 和 Tenki 现在会在命令或客户端
  失败时抛出 `OSError`，在什么都没列出时抛出 `FileNotFoundError`，与本地
  沙箱对非目录路径的既有行为一致；真正空的目录仍报告 `(empty)`，而
  `find -H` 让带符号链接的根仍可列出。([#5264])

- **sandbox：** 拒绝不完整的远程 `list_dir` 遍历，而不是把它当作完整结果
  呈现。`find` 对缺失的起始路径、以及对打印了部分条目后无法读取的文件或
  子目录都退出 `1`，而解析器两种情况都接受 `1`——因此一次中途失败的遍历会
  把可见条目当作一次成功的完整列目返回，`ls` 交给智能体的是一棵静默不完整
  的树。仍无条目时的状态 `1` 依旧抛出 `FileNotFoundError`，而只要有任意
  条目的状态 `1` 现在抛出 `OSError`，指出遍历不完整并建议换用更窄的路径，
  与远程 `glob` 早已应用的同一份契约一致。每个共用远程 `list_dir` helper
  的 provider 都无需 provider 侧改动即可继承它。([#5422])

- **sandbox：** 远程 `grep` 与 `glob` 不再把失败报告为“没有匹配”。这些搜索
  丢弃了 stderr，并从 `head` 取管道状态，因此缺失的搜索根、缺失的
  `grep`/`find` 二进制或不可读的目录树会什么都不打印并以 0 退出——而工具会
  告诉智能体 “No matches found”，而本地沙箱在这种情形下报告的是
  `Error: Directory not found`。现在一个共享包装器会记录搜索命令自身的状态：
  根缺失时抛出 `FileNotFoundError`，任何其他失败——包括在已经打印了部分结果
  之后的 `grep` 2 或 `find` 1，因为调用方无法区分部分结果与完整结果——都抛出
  `OSError`，告诉智能体有些路径无法读取。真正的无匹配仍返回 `[]`。E2B、
  OpenSandbox、BoxLite 和 Tenki 在客户端已关闭时也会抛出，而不是返回空。
  ([#5380])

- **sandbox：** 以行为单位报告 `read_file` 的截断，并点明应从哪一行继续。
  该工具按 `sandbox.read_file_output_max_chars`（默认 50,000）做头部截断，
  其标记告诉模型用 `start_line`/`end_line` 继续，但切口是按字符偏移切下的，
  标记也只报告字符计数——因此切口几乎总是落在某一行中间，模型看到的最后
  一行是一个读起来像完整行的片段，且没有任何东西说明该从哪一行继续。
  在被要求对截断后的文件做下一次读取时，三个模型在 15 次尝试中有 0 次选对了
  `start_line`，偏差达几十行甚至上百行。现在切口落在预算允许的最后一个行
  边界上，标记以行为单位陈述位置并给出确切的续读位置，例如
  `[truncated: showing first 743 of 1828 lines (49746 of 155704 chars). Continue with start_line=744]`
  带范围的读取报告的是文件行号，而不是 provider 的切片相对行号。单个超长
  行仍然在字符上限处截断，因为丢掉它会浪费掉大部分预算，此时标记指向
  `bash`，而不是一次无法返回该内容的 `read_file` 调用。([#5474], [#5478])

- **sandbox：** 强制 PowerShell 使用 UTF-8 控制台，使 CJK 工具输出在 Windows
  上不再乱码。命令运行器通过 UTF-8 管道读取器捕获 stdout，但 Windows
  PowerShell 5.1 除非显式切换，否则以遗留的 OEM 代码页写出控制台输出——
  在 zh-CN Windows 上是 GBK——因此每个 CJK 字符到达时都是乱码，而又因为读取
  器是替换无法解码的字节而不是抛错，损坏是静默的。现在每个 PowerShell
  `-Command` 载荷都会在用户命令运行前把 `InputEncoding`、`OutputEncoding`
  和 `$OutputEncoding` 设为 UTF-8。([#5440])

- **sandbox：** 以感知平台的方式校验 Windows 宿主机上托管的 Lark CLI 沙箱
  运行时。该检查要求一个 POSIX 可执行位，而 NTFS 并不保留它，因此每个候选
  都报告 `st_mode & 0o111 == 0`，Gateway 抛出
  `ValueError: Managed Lark CLI sandbox runtime file is not executable`
  ——使托管的 Lark 运行时在 Windows 开发宿主机上、以及把托管的 Linux CLI
  运行时挂载进沙箱的 Windows Docker 宿主机上都无法使用。POSIX 保持严格的可
  执行位契约不变；在 Windows 上，仅限 Linux 的构件改由内容校验，要求各架构
  二进制具备可执行镜像魔数、启动器具备 shebang。([#5442])

- **sandbox：** Docker-outside-of-Docker 沙箱的端口绑定在 Docker Desktop 上
  默认绑定到回环地址。`DEER_FLOW_SANDBOX_HOST` 在 DooD 模式下默认为
  `host.docker.internal`，它在容器内解析为 Docker Desktop VM 网关，而把沙箱
  端口发布到该地址会让宿主机套接字层以 `WSAEADDRNOTAVAIL` 拒绝绑定——因此
  即使启动成功了，第一个沙箱 shell 动作仍以 `ports are not available` 失败。
  当 Docker server 是 Docker Desktop 且未配置
  `DEER_FLOW_SANDBOX_BIND_HOST` 覆盖时，绑定主机现在是 `127.0.0.1`，
  Docker Desktop 会转发它；显式覆盖仍然优先，原生 Linux DooD 不受影响。
  ([#5446])

- **sandbox：** 在取消被当作失败清理之前排空技能同步 worker。默认的
  `sync_agent_skills_async()` 包装器使用裸的 `asyncio.to_thread()`，因此取消
  等待方会在同步的沙箱变更尚未完成时返回，而 `SandboxMiddleware` 随即在
  provider 工作仍在途中时释放执行持有者——破坏了生命周期契约：代表某个
  持有者启动的阻塞工作必须在该持有者离开边界之前排空。现在该包装器改经
  既有的取消栅栏运行，因此对那些自身不对同步与释放做串行化的第三方和基于
  上传的 provider，顺序也能成立。([#5350])

- **frontend：** 让人工输入卡片与请求它的回合待在一起。在多轮对话中，一张
  既有的 `needYourHelp` 卡片可能漂到下一条用户消息下方，于是时间顺序变得
  误导，一个已回答的请求可能读起来像新一轮的一部分。一条提交前的基线消息
  可能被编进新持久化的用户消息之后，一张仅通过 REST 历史确认的卡片可能
  永远进不了 checkpoint 基线，而已经为当前 run 持久化的步骤可能在一次中断
  之后被抬进上一轮。现在基线消息会恢复在待处理的人类消息之前，经 REST
  确认的卡片算作已确立的历史，而当前 run 自身的步骤留在启动它们的消息
  之下。([#4892])

- **frontend：** 在实时内容合并中保留服务端分配的消息位置。流式更新在替换
  消息内容的同时也会丢掉它的 `deerflow_seq`，于是服务端已经定妥的排序被在
  客户端重算并算错——已加载的 `1,3,5` 历史窗口与 `2,5` 的实时尾部合并后
  渲染为 `1,3,2,5`，长线程（历史分页，或压缩之后恢复的对话）会以乱序显示
  其步骤，直到一次刷新。现在内容与位置分开处理，合并、压缩桥接和渲染账本
  共用同一份位置优先级，使上游已排序的结果不会在下游被重新排序，而异常
  序列值（null、字符串、NaN、非整数、非安全整数）永远不会覆盖一个已知位置。
  ([#5293])

- **frontend：** 在增量流重连之后恢复用户的输入。在较晚一个回合期间刷新，
  可能让重连流在当前人类输入进入持久历史 feed 之前先回放 AI 与工具 chunk，
  于是用户的消息短暂消失，其推理步骤被归到上一轮之下。现在活动 run 的输入
  会在加入增量流之前先从 `kwargs.input` 恢复并合并入最新的持久线程状态，按
  id 去重；如果元数据或状态读取不可用，则原样沿用先前的重连路径。([#5428])

- **frontend：** 即使一个智能体的工具组显式为空，也显示它的技能徽章。徽章
  容器的空值合并链停在工具组计数 `0` 上，因此一个声明为 `tool_groups: []`
  且 `skills: ["data-analysis"]` 的智能体在 Agents gallery 中丢掉了徽章——
  尽管显式为空的工具组列表是有效的，并受 Agent API 与 `update_agent` 工具
  支持。现在容器在两个列表中任意一个至少有一项时即显示。([#5326])

- **frontend：** 把 composer 的斜杠技能建议限定到活动智能体。自定义智能体
  对话可以限制自己能激活哪些技能，包括限定为一个显式空列表，但 composer
  仍提供全局的已启用技能目录——于是智能体可能建议一个它无权激活的技能。
  现在建议会经过活动智能体的允许列表过滤，显式空列表被视为没有可用技能，
  而不是在智能体加载期间短暂泄露全局目录；当一份保存的、带有已选技能 chip
  的 composer 草稿被恢复时，也应用同样的限定。([#5451])

- **frontend：** 删除侧边栏会话前先确认。在某个最近会话的菜单中选择 Delete
  会立即移除该对话及其文件，没有任何确认步骤，尽管删除是不可逆的。现在一个
  对话框会点明该对话并警告删除不可逆，聚焦 Cancel，并在 Cancel、Escape 或
  关闭时保持会话完好；删除待处理期间操作被禁用、驳回被阻止，而删除失败会让
  对话框保持打开并带上底层错误，以便用键盘重试。该对话框挂在虚拟化的侧边栏
  行之外，因此一次列表刷新无法在一次部分删除之后移除重试 UI。([#5406])

- **agents：** 让 Custom Agent 设置对话框留在视口内。选择 **Selected
  subagents** 可能使对话框高于窗口，在一条长长的 worker 描述填满嵌套列表时
  把标题、关闭控件和 Save/Cancel 按钮推到屏幕之外。现在头部与操作按钮位于
  单一滚动表单区域之外，子智能体描述显示两行预览，并有可通过键盘访问的展开
  在不移动焦点或改变复选框状态的前提下滚动进视区，而长名称与描述会换行而
  不缩小复选框。([#5458])

- **frontend：** 让 MCP 配置对话框留在视口内。在 Capability Center 中打开
  一份很长的 MCP server 定义会让 JSON textarea 长过窗口，于是居中的对话框
  裁掉了标题、关闭控件和 Save/Cancel 按钮，在较小的窗口上变得难以编辑或
  关闭。现在对话框受视口约束、在桌面上有更多横向空间，长 JSON 在编辑器内部
  滚动，而标题、Close、Save 和 Cancel 留在滚动区域之外，即使在极小的视口下、
  或遇到很长的服务器名称或校验消息时也是如此。([#5492])

- **frontend：** 在那些可点击、却仍显示默认光标而使其可操作性不清晰的交互
  控件上显示指针光标。现在一个全局选择器覆盖原生按钮、`role="button"` 元素、
  下拉菜单项和命令项，排除原生禁用控件和任何标记了 `aria-disabled="true"`
  的元素；生成的 `ui/` 与 `ai-elements/` 组件不受影响。([#4921])

- **frontend：** 中文本地化文档链接。本地化文档中的 MDX 链接与 Nextra 卡片
  此前在改写时并不知道活动的文档语言，于是跟着快速上手链接走的中文读者被
  送到了英文页面。现在本地化文档布局通过 context 提供该语言，链接改写会
  尊重它。([#5275])

- **runtime：** 仅内存部署在计划清理之下保留其 run 历史。`cleanup()` 此前
  无条件淘汰，因此一个按文档默认 `store=None` 构建 `RunManager()` 的内嵌
  消费者会在清理触发时从历史中丢掉已完成的 run——`get(run_id)` 返回 `None`，
  `list_by_thread()` 丢掉该记录，因为这些读取没有持久副本可以回退。现在淘汰
  以存在后端存储为前提，恢复了仅内存模式此前永久保留的行为；有存储支撑的
  manager 仍在宽限期后淘汰。([#5453])

- **events：** 读取含有 U+0085、U+2028 或 U+2029 的 JSONL 事件记录。三个
  读取器都会把这些 Unicode 分隔符当作记录边界来切分，因此携带其中之一的
  记录在读取时会被跳过——这会在重新打开之后复用事件序列号，并把幂等插入
  变成重复。现在线程读取、run 读取与序列恢复都按物理换行切分；既有有效
  文件无需重写。([#5429])

- **events：** 把每线程的 JSONL 写锁一直保留到文件系统工作落定。在其 worker
  释放期间取消一次存储调用会在追加仍在途中时丢掉锁，于是稍后的一次删除
  可能在被取消的追加重建该记录之前就完成，而一个被取消的混合 run 批可能
  回滚掉一次它已经确认的写入。现在被接纳的变更会在传播取消之前，一直持有
  其锁跨过文件 I/O、回滚与簿记，覆盖 `put`、`put_if_absent`、批量写入和两种
  删除方法；排队的调用方仍可在被接纳前取消，无关的线程保持彼此独立。
  ([#5439])

- **events：** 阻止 JSONL 线程变更在一次删除中分裂到两代锁。
  `delete_by_thread()` 在仍持有每线程锁的同时把它从注册表中移除，因此一个
  已排在旧锁上的变更可能与一个稍后为同一线程解析出新建锁的变更并发运行
  ——在紧跟删除边界处出现重叠的序列号分配与文件变更。现在注册表是一个
  `WeakValueDictionary`，且不再弹出该条目，于是持有者与排队的等待者让同一代
  保持存活直到它们排空，之后该条目自行消失。([#5455])

- **channels：** 让渠道的首次线程创建只使用一代锁。清理逻辑在当前创建者
  退出时无条件移除每会话锁，于是一个失败或被取消的创建者会释放并注销自己的
  锁，而一个排队的创建者正通过它进入，一个迟到的到达者还可能装上新锁并发
  进入——两个调用方为同一会话创建 Gateway 线程，靠后的映射写入胜出，相邻的
  消息被拆到被孤立的线程上。现在手工管理的生命周期被替换为既有的、感知等待者
  的键控锁表，于是会话键跨异常和取消保持同一代可发现，空闲键只在最后一个
  参与者离开后才被回收。([#5480])

- **gateway：** 以数据属主、而非授权身份读取一个线程的 run。列表、keyset
  分页和单 run 读取端点按调用方的授权身份过滤 run 行，而 `start_run` 给它们
  盖的是数据身份戳——两者只在本来就是安全的属主取值上重合，因此受信任的
  内部调用方即使在自己有权操作的线程上也总是看到一个空 run 列表和 404，
  而这个症状很容易被误读为 run 丢失。现在内部调用方会跳过每用户存储过滤器，
  而这些端点的线程可见性已经做了授权；浏览器与 API 会话则保持各自确切的每
  用户过滤器；两个消息读取端点有同样的混淆，也以同样方式修正。([#5448])

- **gateway：** 对消息编辑与重新生成的 helper 路径应用同样的数据身份限定。
  那三个 helper 仍在解析授权身份并把它当作数据过滤器传入，因此内部调用方在
  自己有权的线程上 `regenerate/prepare` 与 `edit-regenerate/prepare` 会以 409
  失败。现在它们按与读取端点相同的方式解析自己的过滤器 id，浏览器与 API
  会话则保持先前的每用户过滤器、以及对跨用户 run 的 409。([#5483])

- **conversation：** 让会话读取器的页面留在内联范围内，并说明何时丢掉了
  文本。一个页面此前是靠切掉放不下的最后一条消息来填满其 20,000 字符上限的，
  而被切掉的后缀永远无法翻页取回——六条各 3,500 字符的消息中最旧的一条回来
  时约 2,500 字符，且 `has_more: false`。更糟的是，超出默认 12,000 字符工具
  输出预算的页面会被 `ToolOutputBudgetMiddleware` 外置，于是模型只看到一份
  摘要加上一份源文本的文件副本，而这是在目标线程里。现在页面按实际适用于
  `read_conversation` 的预算来确定大小（每工具覆盖，否则
  `externalize_min_chars`，以及 `fallback_max_chars`），仍以 20,000 文本字符
  为上限，而放不下的一条消息会完整地开启下一页——于是一项运维设置始终当家，
  且 `tool_output.tool_overrides.read_conversation` 只调整这一个工具。现在
  被截断的结果会带上一条提示，要求智能体承认这一省略、并在声称完整覆盖之前
  索取缺失的材料。([#5421])

- **goal：** 在澄清卡片仍打开时停下目标循环。目标评估器只读取人类与 AI
  消息，因此通过 `ask_clarification` 提出的问题——它以工具结果的形式到达
  ——对它不可见；它判定目标未达成，worker 便排入一次隐藏延续，告诉智能体
  继续工作、除非真正被阻塞否则不要问用户。智能体于是按自己的猜测行事，
  包括对 `risk_confirmation` 问题，而卡片就那样在 UI 里等着。现在一次尾部的
  人类输入请求会在评估器运行之前被检测到，并以既有原因
  `blocked:needs_user_input` 让目标退场；用户的回答是一条新的人类消息，于是
  下一次 run 正常评估，而前面没有助手文本的卡片会报告它为何停下，而不是
  `run_failed`。([#5467])

- **client：** 发出后又被后续某个节点改写的 AI 消息，其新增文本现在也能流式送
  出。`LoopDetectionMiddleware`、`TokenBudgetMiddleware`、
  `SafetyFinishReasonMiddleware`、`SubagentLimitMiddleware` 与
  `TerminalResponseMiddleware` 都会在各自的节点里用同一个 id 改写最后一条 AI
  消息，但流只会把首次见到的 id 记下来，之后一律跳过，因此改写从未送达
  `messages-tuple` 消费方：`chat()` 与 headless `--print` 返回的是改写之前的文
  本，而不是终态错误或强制停止提示；TUI 从未显示停止提示或安全提示；模型节点
  之后追加的 `token_usage_attribution` 也始终没到。values 路径现在会为每个 id
  记住最后一次见到的消息对象，并在快照中持有另一个对象时重新检查它，只把新增的
  文本作为又一次 delta 发出，并把新的 `additional_kwargs` 走既有的仅元数据后续
  事件；未变化的消息仍会被跳过，不再重新抽取文本。不会扩展已发送文本的替换则不
  会重新发出。([#5479])

- **mcp：** 并发初始化时 MCP 会话池不再超出容量上限。`MCPSessionPool` 只在会话
  创建开始之前检查 LRU 容量，而由于初始化需要 await，多个不同的 key 可能各自观
  察到还有空余容量、各自进入 `_inflight`，随后在没有二次检查的情况下被提升进
  `_entries`——让持久会话注册表突破 `MAX_SESSIONS`，并连带保留其所暗示的额外子
  进程与连接。现在会话被提升时会原子地重新检查并强制执行容量，提升时的淘汰受害
  者则经由其属主任务生命周期，在注册表锁之外关闭。([#4962])

- **mcp：** 并行的同步 MCP 调用不再互相取消对方的连接。当内嵌客户端向同一个
  stdio server 派发两次同步调用时，每个包装器都跑在自己的事件循环上，而池会把
  兄弟循环上的存活会话与进行中的创建视为过期——把它们取消或关闭，并以
  `CancelledError` 中止某个工具步骤，而不是返回两个结果。已建立的会话与进行中
  的创建现在按 `(server_name, scope_key, owning_loop)` 归键，因此同一循环内的
  调用方仍共享创建与状态，而不同的循环各自独立，每个属主也只回收自己的记录，包
  括在正常的 `asyncio.run()` 关闭之后。同步调用仍使用彼此独立的子进程会话，也
  不获得任何共享的服务端状态。([#5396])

- **web-fetch：** 抽取出的 Markdown 里的相对目标现在会按其来源页面解析。Jina、
  Browserless 与 InfoQuest 原样返回 HTML 中书写的链接，因此位于
  `https://example.com/docs/current` 的页面会产出 `[Next](../next)`，让智能体拿
  不到任何可以继续跟进的 URL。三个 provider 现在都会把请求的 URL 传给共享抽取
  器，由它把锚点与图片目标相对该 URL、或相对首个可用的文档 `<base>` 解析；只改
  写目标属性的取值，而不是序列化另一棵解析树，因此畸形的标记、注释、脚本与属性
  格式都原封不动地保留，并仍以原样到达 Readability.js。fetch 校验、4096 字符的
  输出上限与线程外抽取均未改变，Python 回退路径也保持纯文本行为。([#5310])

- **community：** Firecrawl 的 `web_fetch` 与 `web_search` 工具现在遵循该工具的
  `base_url`。`_get_firecrawl_client` 只读取 `api_key`，因此 `FirecrawlApp` 总是
  回退到 `https://api.firecrawl.dev`——并且由于只要目标是云端 API 而未设置 key，
  SDK 就会抛出 `Error: No API key provided`，自托管的 Firecrawl 无论怎么配置都
  无法访问。`base_url` 现在会作为 `api_url` 转发，让本地的 Firecrawl 无需云端
  key 即可同时服务这两个工具；未配置 `base_url` 的配置仍与原先完全一样地构造客
  户端。([#5392])

- **community：** Tavily 抽取现在从 `web_fetch` 条目而非搜索配置读取凭据。当
  `web_search` 用 Serper、`web_fetch` 用 Tavily 时，fetch 用 Serper 的 key 构造
  客户端，把独立的 Tavily fetch key 完全忽略了。现在每个工具都从自己的条目读取
  `api_key`，并在未提供时回退到 SDK 的 `TAVILY_API_KEY`，与既有的 Exa 辅助函数保
  持一致。只在 `web_search` 下放置共享 Tavily key 的配置，必须同时在
  `web_fetch` 下也设置它，或让两者都依赖 `TAVILY_API_KEY`。([#5496])

- **client：** `DeerFlowClient.stream()` 现在会把流式工具调用只发出一次，并带上
  完整参数。OpenAI 风格的模型把工具名与 id 放在第一个 chunk 里，不带 id 的参数
  片段放在其余 chunk 里，而客户端为每个 chunk 都发出一个 `messages-tuple`
  tool_calls 事件，每个都只依据那一个 chunk 解析——因此完整调用（它确实出现在
  values 快照里）反而因为其消息 id 已在 `streamed_ids` 中而被跳过。工具本身仍以
  正确的参数运行；错的只是事件流，在 TUI 里工具卡片显示的是 `bash` 而详情为空，
  而不是那条命令。现在每个消息从 values 快照只发出一个事件，而非流式模型的完整
  AI 消息与流式文本则不受影响。([#5408])

- **browser：** 浏览器会话的拆除不再随调用方的取消而中断。
  `BrowserSessionManager.close_session()` 会在 await 其关闭之前先把会话从注册表
  中移除，而该关闭又直接 await 私有的 Playwright 循环，因此此刻的取消会穿过
  `asyncio.wrap_future()` 传播到清理逻辑本身——留下浏览器进程与 context 成为孤
  儿，会话却已不在注册表中，也没有属主再来重试。`close_all_sessions()` 在更大规
  模上有同样的属主问题：它先清空整个注册表，因此关闭第一个会话时的取消会让之后
  每个会话都彻底没有安排任何拆除。现在拆除会在任何可取消的 await 之前提交给私有
  循环，并在 `asyncio.shield()` 之后 await，而 close-all 会在其首个 await 之前先
  安排好每个会话，并对组等待加 shield。调用方仍会收到 `CancelledError`；只有已
  经启动的清理的属主身份与它隔离了。([#5444])

- **browser：** 无论工具字段顺序如何都能检测到浏览器依赖。启动期的依赖检测只
  在 `name` 是 YAML 列表项的第一个 key 时才认得该工具名，因此把 `name` 移到
  `use` 或 `group` 之后，工具配置仍能工作，却静默地把 browser extra 从
  `uv sync` 中漏掉，让浏览器工具没有必需的依赖。现在直接的 `name` 字段在工具条
  目中任何位置都能被认得，按缩进追踪可防止嵌套选项内部的名称去启用该 extra，而
  检测器仍保持仅用标准库，因为它运行在依赖安装之前。([#5456])

- **setup：** 同一个 pre-sync extras 检测器现在按 `utf-8-sig` 读取
  `config.yaml`。PyYAML 能接受前导的 UTF-8 BOM，但检测器按纯 `utf-8` 读取该文
  件，把 BOM 留在了第一行上，因此其锚定的章节模式无法认出合法配置的开头章节，
  并漏掉了它声明的 extras——`postgres`、`browser` 与 `ollama` 的检测在其章节位
  于最前时都以同样方式失败，而同一份文件的纯 UTF-8 副本却可以正常工作。
  ([#5504])

- **video：** 把 `--aspect-ratio` 转发进 Gemini Veo 请求。该技能 CLI 接受此旗标
  并传给 `generate_video()`，但 Gemini 分支仅用 `instances` 构造它的
  `predictLongRunning` 请求体，把该值丢掉了，因此无论参数是什么，每次 Veo 请求
  都按 provider 默认比例渲染。现在它作为 `parameters.aspectRatio` 发送。
  ([#5388])

- **channels：** WeCom 的两条对外路径都发送无上限的文本，而 bot 协议把内容上限
  压到 20480 UTF-8 字节，这个门槛一份深度研究报告轻易就能越过。超过上限时，
  `_send_with_retry` 重试三次后放弃：流式路径让回复卡在中途，从未发送过
  `finish=true`；推送路径则把回复整个丢弃。流式回复现在在 UTF-8 字符边界上截
  断，其后带一个可见的截断标记——一个流承载整条回复，因此不会在中途断开——而
  没有可回复帧的主动推送（例如定时任务通知）则按换行边界拆成顺序的 markdown 消
  息，让完整内容仍能送达。两条路径现在都以 UTF-8 字节而非字符来度量载荷。
  ([#5148])

- **channels：** 入站 WeChat（iLink）与 WeCom 媒体在任何大小限制生效之前就已
  被完整下载，而下载目标又是一个直接取自消息 payload、未做任何目的地校验的
  URL，于是一个确实超限的附件会在遭到拒绝之前先把 Gateway 的内存顶上去。两个
  频道现在都会流式传输，一旦超过 `max_inbound_image_bytes` /
  `max_inbound_file_bytes` 就在传输途中中止，而精确的解密后大小检查仍保留为
  第二道防线。入站 `full_url` 被限制为 http/https 加一份按点边界的主机后缀允
  许列表，默认为 `qq.com` 系列与已配置的 CDN 主机，可用
  `channels.wechat.allowed_media_hosts` 与
  `channels.wecom.allowed_media_hosts` 扩展，其中 WeCom COS 门禁固定为已验证的
  Tencent Cloud APPID 形态，WeCom 管理端读取器还有 50 MB 的传输中上限。读取
  器会请求 `Accept-Encoding: identity` 并拒绝任何残留的 `Content-Encoding`，
  因此 httpx 无法在测量之前把压缩过的响应体膨胀到超过上限。格式正确且未超限
  的媒体不受影响；超限或不在允许列表中的媒体现在会被跳过，并附上指明原因的警
  告。([#5225])

- **channels：** 现在单条无法解码的 WeChat 消息不会再拖累同批其余消
  息。`_poll_loop` 在收到整批消息后立刻持久化 `get_updates_buf` 游标，随后逐
  条迭代 `data["msgs"]` 且没有按消息隔离错误，于是只要有一条消息的处理抛出异
  常，现实中的触发因素是损坏或无法解密的附件，例如被截断的加密图片 payload，
  循环就会中断，而游标此时已经越过整批消息。失败消息之后的每条消息都会被永久
  丢弃，下一次轮询也不会重新拉取它们。现在 `_handle_update` 在按消息包裹的
  `try`/`except` 中运行，因此同批消息仍能送达 bus，失败会连同其消息 id 一起
  记入日志，而游标仍会在整批消息全部尝试过之后前进。([#4231])

- **channels：** 当 Discord 客户端线程死亡时，原因是 token 失效或不可恢复的
  关闭，`Client.start()` 会返回，并留下一个已停止但未关闭的事件循环，于是
  `call_soon_threadsafe` 排入了一个永远不会执行的回调，而 `send`、`send_file`
  与 `_get_channel_or_thread` 中那个没有上限的
  `await asyncio.wrap_future(...)` 会永远挂住。每次向已死频道发出的消息都会
  从默认五人的 worker 池里永久占用一个 `ChannelManager` worker，因此区区几条
  消息就能冻结所有 IM 频道的入站处理，而不仅是 Discord。这些跨循环调用现在统
  一经由一个辅助函数，把等待时间限制在 `DISCORD_OUTBOUND_TIMEOUT_SECONDS`（30
  秒），文件上传则另有 `DISCORD_UPLOAD_TIMEOUT_SECONDS`（120 秒），这样缓慢
  的上行链路加上较长的 429 retry-after 就不会取消一次健康的传输，事件循环缺
  失或已停止时则会关闭该协程并立即抛出异常。`DiscordChannel.is_running` 现在
  也要求客户端线程存活，正如 `FeishuChannel` 此前的做法，因此就绪轮询会重启
  频道，而不是把一个已死的频道当作健康；`start()` 失败时，半启动状态的实例现
  在会被停止并丢弃，这样反复的就绪重试就不会在 bus 上累积陈旧的对外监听
  器。([#5227])

- **channels：** Discord 线程映射在线程创建之后于事件循环之外持久化，因此进
  程若在创建与其后台写入之间被杀掉，仍可能丢失最新的映射，并让某个 Discord
  线程在重启后无法访问。`stop()` 现在会把内存中的映射刷写到磁盘，并做了包
  装，使关闭路径永不被阻塞，这是在硬杀窗口之上的一张尽力而为的兜底网，而不是
  新的写入路径。([#5461])

- **channels：** 在 Telegram 频道配置中启用 `rich_messages` 会让每条最终对外
  消息都渲染成一行损坏的单行文本：像 `/help` 这样的命令菜单与普通的错误回复
  都被经 `sendRichMessage` 以 `rich_message.markdown` 发送，而后者会合并单个
  换行，并剥掉菜单所依赖的 `<name>` / `<skill-name>` / `<task>` 尖括号
  token。现在只有 `rich_messages` 已启用 *且* 文本确实包含某种富文本构造，即
  围栏代码块、表格行或分隔行、任务列表、`[text](url)` 链接、粗体、斜
  体、`<details>` 块或 `$$` 数学式时，消息才会以富文本形式发送。该检测器刻意
  保守，要求表格必须让该行以 `|` 开头，因此 `/help` 中像
  `/goal [condition|clear]` 这样的一行永远不会触发它。([#5470])

- **community：** InfoQuest 的 reader、web search 与 image search 调用
  `requests` 时没有设置传输层超时，因此即使配置了远程 crawl 的 `timeout` 字
  段，端点停滞仍会让同步 worker 无限期等待。三处调用点现在共享一个 30 秒的连
  接/读取非活动上限；crawl 超时与导航 payload 字段、成功的解析以及既有的
  `Error:` 返回都未改变。这限制的是非活动时间，而非总墙上时钟时间。([#5315])

- **models：** 请求准入限流器在两次独立的加锁中分别决定立即准入与入队，因此
  一个阻塞型调用方可能观察到下一个许可尚未到期、在入队之前被挂起，随后在许可
  到期而等待队列仍为空时被更新的调用方抢先：新来者拿走了许可，较早的调用方只
  能再等一个间隔，或在 `max_wait_seconds` 较短的情况下超时，而较晚的那个请求
  却成功了。立即准入与 FIFO 入队现在是一次加锁保护的单一决策。非阻塞调用仍会
  快速失败且永不入队，队列化限速、取消、超时、队列容量与无突发行为均未改
  变。([#5459])

- **uploads：** 上传文档的大纲把任何以 `#` 开头的行都当作标题，因此一份在
  `# Real section` 之前有 51 行 `#tag` 的文档会耗尽所有大纲槽位，把真正的章
  节藏起来；缩进四个空格或用制表符的注释会变成假标题，可选的结尾井号也会留在
  标题里。提取器现在按原始行匹配根层级的 ATX 语法，即一到六个井号、空格或制
  表符分隔符或行尾、最多三个前导空格，并在既有的粗体清理之前剥掉合法的结尾井
  号。物理行号、PDF 结构标题、围栏代码排除与标题数量上限均未改变，扫描器仍保
  持有界，而不会变成一个 Markdown 解析器。([#5316])

- **uploads：** 单个 200,000 字符的段落会产出 199,999 字符的上传预览，尽管有
  五行的限制；过长的合法标题也会绕过 50 条的上限，而该上限实际上是上下文大小
  的约束。大纲标题现在统一截断到 200 字符，回退预览文本则截断到 2,000 字符并
  跨所有行，省略标记也计入这些预算。物理行号、短文本、既有的标题与预览数量，
  以及原始文件字节都得到保留；这约束的只是返回的摘要文本，而不是文件扫描内
  存，也不是跨上传的总预算。([#5323])

- **doctor：** 在全新克隆上，先 `make config` 再 `make doctor` 会报出四个错
  误，而其中只有一个是真实的：`config.example.yaml` 提供的 `models:` 键里每
  个条目都被注释掉了，它解析为 `None`，于是 `.get("models", [])` 里的 `[]`
  默认值从未生效，一个宽泛的 `except` 又把由此产生的 `TypeError` 渲染成三条
  `'NoneType' object is not iterable` 检查结果。新用户会在 `make doctor` 本
  应减少困惑的那一刻看到一副安装损坏的样子，而他们其实只是还没有配置任何模
  型。现在当没有配置任何模型时 LLM 检查会跳过，只留下可操作的
  `models configured` 失败及其 `make setup` 提示；一旦配置了模型，一切都不会
  改变。([#5296])

- **scripts：** `detect_uv_extras.py` 从 `config.yaml` 解析 uv extras，使
  `make dev` 不会在每次重启时清掉可选依赖，但它没有针对 Ollama 的规则，于是
  配置了 Ollama 模型时它什么都不返回，`serve.sh` 便运行了不带 `--extra ollama`
  的 `uv sync`，`langchain-ollama` 就从一套能正常工作的环境里被卸载了。随后
  配置的模型会以 `ModuleNotFoundError: No module named 'langchain_ollama'`
  失败，而没有任何线索指向 `make dev` 才是原因，尽管 `make doctor` 刚刚报告
  该包已安装。现在配置 Ollama 模型会让 `make dev` 传入 `--extra ollama`，与
  `database.backend: postgres` 传入 `--extra postgres` 的方式相同；不含 Ollama
  模型的配置不受影响，`config.example.yaml` 中被注释掉的 Ollama 示例也会被正
  确地忽略。([#5318])

- **docker：** 在 Windows Git Bash 上，`make docker-start` 与 `make up` 会无
  条件中止，并报出 `Docker socket not found at /var/run/docker.sock —
  AioSandboxProvider (DooD) will not work.` MSYS2/Git Bash 在该路径下并没有
  物理的 Unix socket，Docker Desktop 使用的是命名管道，尽管守护进程原生支持把
  `/var/run/docker.sock` 挂载进 Linux 容器，因此这项检查永远不可能通过。在
  `MINGW*`、`MSYS*` 与 `CYGWIN*` 下，预检现在改为验证 `docker info` 的连通
  性，而不再要求存在 socket 文件；POSIX 主机在缺少 socket 时仍会快速失
  败。([#5371])

- **deploy：** 在 Windows Git Bash 上，`make up` 会在容器启动阶段失败，报出
  `mkdir C:\Program Files\Git\var: Access is denied.` `scripts/deploy.sh` 导
  出了 `DEER_FLOW_DOCKER_SOCKET=/var/run/docker.sock`，而 MSYS 在调用原生
  `docker compose` 时把这个已导出的值转换成了 Windows 主机路径，于是
  `docker-compose.dood.yaml` 挂载了
  `C:\Program Files\Git\var\run\docker.sock`，守护进程便试图创建主机上并不存
  在的目录。socket 现在保存在一个未导出的局部变量里，正如 `scripts/docker.sh`
  此前的做法；在 Windows Git Bash 上，当该变量持有默认值时会将其 unset，让
  Compose 展开它自己的字面量 `/var/run/docker.sock`；运维人员设置的自定义
  socket 路径仍会照常传入。([#5402])

- **MCP：** 从工作区变更排除内部 stdio 临时目录 `.mcp/tmp`。([#4898])
- **MCP：** 持久任务提交中途取消时同时取消远端任务。([#4933])
- **沙箱：** 接受文档中的 E2B reconciliation 配置字段。([#4772])
- **沙箱：** 按文件、挂载及整个上传过程限制 E2B mount 上传的大小、文件数和时间。([#4812]、[#4842])
- **沙箱：** 保留 E2B 同步文件名尾部空白并容忍越界远端 mtime。([#4861])
- **沙箱：** 配置解析时拒绝 Redis 所有权中的非有限租约时间值。([#4960])
- **沙箱：** 结构化技能读取经沙箱 provider 路径映射解析，与 `ls`/shell 使用同一启用状态投影。([#4792])
- **技能：** moderation scanner 支持 Responses API content block，合法技能管理决策不再误判不可解析。([#4936])
- **记忆：** Honcho 与 Mem0 在配置解析时拒绝非正或非有限的 timeout/字符上限。([#4783]、[#4823])
- **记忆：** 自定义智能体 bootstrap 事实限定到所选智能体 bucket。([#4804])
- **Artifact：** Windows 支持原子保存；读取响应提供 SHA-256 ETag，使普通 HTTP LAN
  等无 `crypto.subtle` 环境也能预览和编辑。([#4629]、[#4865])
- **前端：** 长 run 前后保持会话顺序稳定，用户消息不再重复或落到自身步骤之后，
  mid-run 页面重载后回合步骤也不再出现在触发该 run 的用户消息之前。([#4620]、
  [#4660]、[#4834])
- **前端：** HTML artifact 注入 base href 时不再把 `<header>` 误判为 `<head>`。([#4625])
- **前端：** 落地页案例通过公开只读 `/showcase/` 路由打开。([#4635])
- **前端：** 聊天页按置顶状态排序。([#4643])
- **前端：** Markdown inline code 中的 `<think>` 保持原样，并恢复纯 reasoning 回合的复制按钮。([#4647])
- **前端：** 模型加载失败时显示工作区错误 banner 与重试操作。([#4840]、[#5021])
- **前端：** 后续回合流式输出时仍保留已完成助手消息的复制等操作。([#4844])
- **前端：** Browser Live 重连成功后保持新连接，不再立即拆除并再次重连。([#4951])
- **前端：** 复制 Lark 授权链接时复用 clipboard fallback。([#4767])
- **前端：** 统一使用“DeerFlow”大小写并修复落地页 “What's New” 标题。([#4970])
- **渠道：** 用固定 worker pool 与有界队列限制入站流量，关闭时等待真实跨线程任务。([#4800]、[#4816])
- **渠道：** 飞书、Telegram 与企业微信发送附件时把文件 IO 移到 worker 线程。([#4633])
- **渠道：** Telegram connection identity 查询回到 Gateway 事件循环执行。([#4815])
- **飞书：** 接收文件保持事件循环非阻塞，避免重名覆盖、越界写入，并让单个附件失败不阻塞其余消息。([#4627]、[#4903])
- **钉钉：** 命令分类前剥离前导 `@bot`，群聊中的 `/new` 等命令可被识别。([#4724])
- **Discord：** 渠道停止后不再启动 typing-indicator 循环。([#4752])
- **企业微信：** 序列化 WebSocket 启停并等待 SDK 接收任务真正结束。([#4762])
- **Buzz：** 用持久 seen-id store 丢弃重连后的重复事件。([#4888])
- **Lark：** 沙箱内 CLI lock 目录保持可写，含凭据的 config 根目录仍为只读。([#4701])
- **调度器：** 手动触发也遵守全局 `max_concurrent_runs`，达到上限返回 HTTP 409。([#4769])
- **调度器：** 读取时转换序列化的任务时间戳。([#4785])
- **调度器：** 支持安全的多实例恢复，启动时不会把 peer 的活动 run 当成本地残留；
  通过 `scheduler.multi_instance` 显式启用。([#4713])
- **调度器：** busy 的定时 occurrence 改为进入持久队列而非跳过，由
  `scheduler.queue_timeout_seconds` 限制等待并可跨 Gateway 重启。([#4918])
- **CLI：** headless `--print`、`--json` 与 `--cli` 新增 `--recursion-limit`。([#4615])
- **开发：** backend `make dev` 的 Uvicorn watcher 排除运行时状态，智能体写文件不再重启 Gateway。([#4759])
- **开发：** 诊断脚本按自身位置解析路径，可从任意工作目录运行根诊断命令。([#4736])
- **Docker：** 加固本地与容器启动：`make up` 等待健康检查，允许缺失 `.env`，生产
  环境可写 extensions 配置，运行数据不进入构建上下文，日志命令正确解析 checkout，
  默认回环 origin 可完成 dev setup hydration。([#4658]、[#4806]、[#4852]、[#4853]、[#4956]、[#4959])
- **网关：** 为持久化消息标记服务端权威的 feed 位置，避免历史超过一页且触发上下文
  压缩后，较早的用户消息消失或跳到步骤流中间。([#4696])
- **Lark：** 托管凭据切换时，先清除旧应用的 OAuth 数据再写入替换项，从而保留新
  app secret，后续浏览器授权不再解析到空的 `client_secret`。([#4820])
- **消息：** 移除旧版 `<uploaded_files>` 标签处理：后端将 #4174 之前的写法视为
  普通内容，仅剥离 `<current_uploads>`；前端继续剥离旧标签，确保历史会话仍能干净
  渲染。([#4826])
- **技能：** 在写入门控处拒绝空的 `SKILL.md` description，与 loader 的既有要求
  保持一致；编辑自定义技能时，空 description 不再先写入一个随后被 loader 拒绝、
  从而破坏磁盘技能的文件。([#4867])
- **沙箱：** 将 `bash`、`ls`、`glob`、`grep`、`read_file`、`write_file`、
  `str_replace` 和 `task` 面向模型的 `description` 参数统一改为可选（默认空），
  provider 省略该参数时不再在执行前被拒绝。([#4878])
- **沙箱：** 限制 Windows 命令执行：host 命令在新进程组中运行，超时后通过
  `taskkill /T /F` 终止，避免子进程使调用一直保持打开；输出继续使用现有的
  10 MiB 有界捕获。([#4946])
- **沙箱：** 将 Windows MSYS 路径转换排除限定到安全的虚拟路径前缀，不再全局
  禁用转换，使依赖正常路径转换的 host-native CLI launcher 恢复工作。([#5003])
- **技能：** app config 热重载后重新构建按用户的技能存储，避免其继续绑定到旧配置
  实例中的路径。([#4972])
- **技能：** 解析可移植的 `allowed-tools` scalar 时感知括号，使 `Bash(tvly *)`
  这类条目保持完整；未匹配括号会被拒绝而非静默拆分，参数限定条目保持字面含义，
  不会扩大访问范围。([#4984])
- **智能体：** 规范化 `Command` 结果中返回的 `ToolMessage`，错误 payload 不再默认
  获得成功回执，工具进度追踪也能正确识别。([#4977])
- **config：** `use_previous_response_id` 在 `config.yaml` 的模型条目里是可
  用的；它并非 `ModelConfig` 字段，只经由模型工厂的 `extra="allow"` 透传抵达
  `ChatOpenAI`；但它从未被记录，读起来又像是 `use_responses_api` 的同义词。
  事实并非如此：`use_responses_api` 选择的是端点，而
  `use_previous_response_id` 则把 Responses API 从每轮重放完整历史切换为在服
  务端状态上串接。`config.example.yaml` 中的 OpenAI Responses API 示例新增了
  一行被注释掉的 `use_previous_response_id: false`，并注明它会原样转发给
  `ChatOpenAI`、串接起来的上下文仍按 input token 计费、以及客户端的历史改写
  只在历史被重放时才生效。仅新增注释，没有 schema 变更，没有新的 `ModelConfig`
  字段，也没有 `config_version` 版本号提升。([#5359])

- **MCP：** `get_session` 在 eviction 期间被取消时拆除 in-flight session owner，
  避免调用方取消后泄漏 owner task 或超时后仍保持挂起。([#5008])
- **MCP：** 普通 stdio 工具在 transport 断开后可重新连接：仅当失败的 pooled
  session 仍在注册时将其淘汰，原始错误照常返回且不自动重放，后续重试会启动新的
  子进程。([#5018])
- **MCP：** 持久 MCP 任务轮询发生协议超时时保留 pooled stdio session——408
  并非断开——使任务状态得以保留，下一次轮询不再报告 `task_not_found`。([#5027])
- **MCP：** 在配置边界拒绝无法作为 HTTP header value 传输的凭据（尾部换行或空白、
  非 ASCII），避免 transport 异常回显完整值并将 secret 泄漏到模型上下文、
  checkpoint 和 trace。([#5066])
- **子智能体：** poller 意外退出时清理后台任务条目，提交失败时移除 PENDING registry
  条目，避免失败或崩溃的轮询泄漏条目，或让子智能体在无人管理的情况下继续运行。
  ([#5069])
- **子智能体：** 在提交失败路径停止僵尸 PENDING registry 条目，并直接根据 waiter
  长度计算容量快照中的 queued 数量，避免遍历被其他线程并发修改的 deque。([#5086])
- **渠道：** 将 `ChannelStore` 读取与 mutation 同步，`get_thread_id()`/
  `list_entries()` 不再触发 `dictionary changed size during iteration`。([#5083])
- **Discord：** 强引用 ack-reaction task，并在关闭时将其 drain，避免 GC 静默丢弃
  reaction 或在重启周期之间固定住 channel。([#5049])
- **Buzz：** 将 seen-event 持久化移出事件循环，使用合并的原子写入；写入过程中有
  新事件时保留 dirty generation，并在关闭时等待最终 flush。([#5103])
- **流式传输：** subscriber 使用过期 cursor 重连到空或已 drain 的 stream 时，
  `MemoryStreamBridge._make_gap` 不再触发 `IndexError`。([#5047])
- **上传：** dedupe 文件名时在 UTF-8 code point 边界截断 stem，使其保持在 255-byte
  上限内；两个仅 dedupe suffix 不同的最大长度文件现在都能成功上传，不再导致整个
  batch 失败。([#5059])
- **前端：** 格式化结构化上传错误详情（FastAPI validation issue、对象、数组），
  不再显示 `[object Object]`。([#5071])
- **前端：** 无需重载即可在当前聊天 header、document title、搜索结果和 metadata
  cache 之间同步重命名后的会话标题。([#5045])
- **前端：** 将已选模型名称限制在 selector button 宽度内，过长名称会在 composer
  和 sidecar 中显示省略号，而不再溢出。([#5050])
- **前端：** 长子任务卡片标题截断为单行并提供 tooltip；当委派模型省略
  `description` 而回退到完整 prompt 时，不再撑破聊天布局。([#5136])
- **开发：** 所有平台的前端开发服务器默认使用 Webpack
  （`DEER_FLOW_DEV_BUNDLER=turbo` 可重新启用 Turbopack），避免 Turbopack 在
  macOS 上泄漏 PostCSS worker、在 Windows 上发生 runtime panic。([#5036]、[#5133])
- **脚本：** 使用显式 interpreter（`bash scripts/...`）运行仓库 shell script，
  避免 zip/tarball 下载、`core.fileMode=false` 或非 POSIX 文件系统导致 executable
  bit 丢失后，`make docker-start` 等命令以 `Permission denied` 失败。([#5031])
- **依赖：** 改为依赖重命名后的 `tenki` package，而非已从 PyPI 移除的
  `tenki-sandbox`（import 仍为 `tenki_sandbox`），使干净 checkout 能在
  `make dev`/`uv sync` 时正常解析依赖。([#5087])
- **记忆：** 配置为终止回合的记忆读取现在会抛出与后端无关的 `MemoryReadError`，
  且 prompt 装配阶段不会再吞掉它：严格模式的 OpenViking（`read: raise`）、Mem0
  与 Honcho 读取都会传播；OpenViking 作用域解析失败遵循配置的读取策略；5 秒注入
  deadline 同样遵循该策略（fail-open 时无上下文继续，严格模式以超时为原因抛出）。
  ([#4726])
- **persistence：** 在不启用它的前提下，先加上按线程的 incarnation token 所
  需的存储基础。新增可空的 `threads_meta.incarnation` 与
  `mcp_tasks.thread_incarnation` 列，即一个新的 Alembic head，使任务可以绑定
  到被复用的线程 ID 所属的那个具体线程，因为已删除线程的 ID 可能被后来的线程
  占用，而持久化的 MCP 工作会比这次删除活得更久。新建的线程记录会被赋予一个
  随机的 32 字符 incarnation，并仅在该线程属于任务用户、或是无属主的遗留行时
  才复制进新的 MCP 任务行；查询与插入在 SQLite 上通过标量子查询、在 PostgreSQL
  上通过 share lock 保持原子。目前还没有任何代码读取这些字段，它们也被排除在
  线程与 MCP 任务的 API 响应之外，且两列都可空、无默认值，从而让较旧的二进制
  文件在滚动部署期间仍能继续写入。([#5216])

- **scripts：** 在原生 Windows 上，`shutil.which("pnpm")` 遵循
  `PATH`/`PATHEXT` 的解析规则，可能选中一个通用的 `pnpm` 匹配，即 `.exe` 或
  `.bat`，或位于更早路径上的包装脚本，而不是 npm 安装的 `pnpm.cmd` 包装脚
  本。共享的主机运行器现在会先检查 `pnpm.cmd` 与 `corepack.cmd`，再检查那些
  通用名称，与仓库既有文档中记录的 Windows 命令选择顺序一致；POSIX 上的解析
  顺序未变。([#5305])

- **tests：** 在一位 Windows 贡献者的主机上，后端测试套件跨七个文件失败了 68
  个 shell 脚本测试，而它们没有一个是由于被测代码本身有问题。CreateProcess
  会先搜索 `System32` 再搜索 `PATH`，因此 WSL 的 `bash.exe` 启动器赢下了每一次
  `["bash", ...]` 的派发，却又无法针对 Windows 检出路径运行仓库脚本：在非英语
  Windows 上，它那条本地化的 UTF-16LE 警告会击穿 harness 的管道解码，把真正
  的失败埋在 `TypeError` 背后；`sh` 在 MSYS2 之外并不存在；而
  `dev-entrypoint.sh` 的 `command -v python3` 探测选中的是 Microsoft Store
  的别名存根，它们在执行时会以 49 退出。各套件现在通过一个共享辅助函数来解析
  shell，它镜像了仓库的 Git Bash 包装脚本发现逻辑，并显式拒绝 WSL 启动器与
  Store 存根；在不存在 Git Bash 的地方则干净地跳过。POSIX 与 CI 的行为未
  变。([#5404])

- **tests：** 在 Windows 主机上，跨三个套件的六个测试纯粹因路径分隔符的写法
  而失败。provisioner 的 `join_host_path` 有意保留主机原生风格，甚至有一条显
  式的 `PureWindowsPath` 分支，而 `os.path.normpath` 在那里会把 POSIX 形式的
  输入用反斜杠重新拼写，因此它构造的 `hostPath` 字符串、docker `--mount` 的
  `src=` 写法，以及 review CLI 的 `PYTHONPATH` 都与 POSIX 风格的字面量对不
  上。断言现在会在比较之前先把主机原生的一侧规范化，这在 POSIX 上是空操作，
  因此 CI 的期望值保持逐字节一致；生产行为未变。([#5413])

- **tests：** 技能 request-scoped-secrets 套件中的五个测试在 Windows 主机上
  失败，而两个负向检查则以空洞的方式通过，因为探针里嵌入了 POSIX 语
  法：`LocalSandbox._get_shell()` 在那里解析为 PowerShell，其中 `$VAR` 是一
  个未定义的 PowerShell 变量，会展开为空，因此正向检查永远看不到注入的值，而
  `"secret" not in out` 断言实际上是在与空输出比较。探针现在会按生产实际解析
  出的 shell 的语法来渲染，PowerShell 下为 `$env:NAME`，cmd.exe 下为
  `%NAME%`，POSIX shell 下为 `$NAME`，因此负向检查在 Windows 上真正验证了擦
  除效果，而按调用划分作用域的用例也证明了注入的值确实到达了第一个子进
  程。POSIX 上的输出在形式上未变。([#5415])

- **tests：**
  `test_run_on_isolated_subagent_loop_survives_caller_loop_teardown` 在 CI
  负载下、在无关的 PR 上，以及 `main` 自身上都间歇性失败。竞态出在测试里，而
  不是 `run_on_isolated_subagent_loop` 中：那个辅助函数就是
  `asyncio.run_coroutine_threadsafe`，它的 `concurrent.futures.Future` 只有
  在协程返回之后才会被标记为完成，但测试从协程内部发出信号并立刻断言
  `done()`，于是主线程可能在 future 仍处于 `pending` 时就醒了过来。断言现在
  会在检查 `done()` 之前先阻塞在 `result(timeout=10)` 上；没有引入 `sleep`，
  被测行为也未改变。([#5299])

- **tests：** checkpoint 保留需要一份可执行的声明，说明一次删除绝不可以破坏
  什么；一个只保留最新 N 个的提案就曾在评审显示它会静默破坏分支与时间旅行的
  父链语义之后被撤回。新套件把六种保留场景固定在 memory、SQLite 与 Postgres
  三套 checkpointer 上：完整 schema 与 delta schema 各自按步骤的增长基线；删
  除分支祖先会以 `CheckpointLineageError` 大声失败，而不是静默破坏分支或重新
  生成；删除一个显式的恢复目标会移除恢复入口；挂起的写入是被保留的状态，而非
  垃圾；末尾仅含时长的叶子与叶子的同级分支（真正的分叉路径）可以被安全删除。
  一份配套草案记录了受保护的集合、可证明安全的删除形态，以及带孤儿记账的联合
  表机制，供未来任何 `max_checkpoints_per_thread` 或 TTL 工作对照校
  验。([#5255])

- **记忆：** 删除或清空自定义智能体时会取消缓冲中的记忆抽取，待处理的防抖定时器
  不再复活已删除的按智能体记忆作用域，也不会用过期的待处理更新覆盖新的清空结果。
  ([#5123])
- **智能体：** 当上传（或其他）上下文包装被注入消息文本时，会话标题改用用户的原始
  消息内容生成，标题不再引用服务端注入的 `<current_uploads>` 上下文；仅含附件的
  消息保持 `New Conversation` 兜底。([#4729])
- **智能体：** 分数形式的摘要触发阈值会基于模型声明的 `context_window` 解析（现已
  转换为 LangChain profile），无法解析的分数子句降级为永不触发的阈值并给出告警，
  而不是让整个智能体构建崩溃；百分比风格与非有限的触发值会在配置加载时被拒绝。
  ([#4901])
- **智能体：** 仅当搜索模式无法解析主应用配置时，自定义智能体存储才回退到文件存储
  ——非法配置与缺失配置路径会直接暴露，而非静默切换存储后端——异步智能体路由中的
  store IO 也移出事件循环。([#4952])
- **中间件：** 循环检测的硬停止在整个工具调用批次内生效：选中软告警后不再结束检查
  ，同一响应中较晚跨过运营方配置硬上限的调用会被拒绝，而不是随早前的告警一起放行
  。([#5245])
- **沙箱：** 五个远程沙箱 provider（E2B、OpenSandbox、AIO、Tenki、BoxLite）的
  `list_dir` 与 `glob` 原样返回文件名，不再剥离空白，名称以空格开头或结尾的文件
  不会列在不存在的路径下。([#4980])
- **沙箱：** 共享同一会话沙箱的并发子智能体在进程级执行租约与任务作用域的 AIO
  shell 会话下运行：一个兄弟节点完成不再在他方仍在运行时释放共享沙箱，也不会损坏
  隐式持久会话；发生损坏后会晋升健康的替换会话，而不是继续使用它。([#5134])
- **沙箱：** Bash 工具引导智能体用证据（`uname -s`、`sw_vers`、`uname -a`）检测
  执行环境，而非依赖模型假设；被拒绝的 host 路径会指引它改用纯命令探测或允许的
  虚拟路径，而不是重复被拦截的命令。([#5111])
- **沙箱：** Docker AIO 兼容 capability allowlist 加入 `FOWNER`，启动时会
  `chmod /run/user/1000` 的 AIO 镜像（如 1.11.0）在加固后的默认 capability 下
  可以再次启动，`no-new-privileges` 保持开启。([#5163])
- **沙箱：** 文件追加不再在预读失败时破坏已有内容：E2B 追加只把“文件不存在”类
  错误视为空文件，其他错误直接抛出，不再用追加的尾部覆盖整个文件；AIO 追加改用
  服务端原生 append 模式，完全不需要预读。([#5261]、[#5278])
- **技能：** 技能 Markdown 显式以 UTF-8 读取，默认代码页非 UTF-8 的 Windows 主机
  上，本地化技能不再以 `UnicodeDecodeError` 校验失败。([#4995])
- **MCP：** 运行时配置变更后 MCP 工具缓存可以重新初始化：此前的模块级
  `asyncio.Lock` 绑定到已关闭的事件循环，且初始化标志无同步保护，导致更新后的
  每次调用都以 `Lock is bound to a different event loop` 失败，或在多个 worker
  线程间产生初始化竞态。([#5062])
- **MCP：** 同步包装的 MCP 工具保持 LangGraph `ToolRuntime` 注入（无注解的同步
  包装器现在对 `functools.wraps` 透明），按用户的作用域解析与持久任务提交不再以
  `runtime=None` 运行——此前这会让完成通知 run 落到默认 lead 智能体而非该会话的
  自定义智能体。([#5164])
- **认证：** 重复的 OAuth 身份不再误报“Email already registered”——两类完整性
  冲突已区分——OAuth 身份的部分索引也声明了 `postgresql_where`，Postgres 会按
  意图构建部分索引而非全量索引。([#5026])
- **前端：** 移动端侧边栏触发按钮在普通与自定义智能体欢迎页保持可点击；此前换行的
  （较长的本地化）欢迎文案在相同 `z-index` 覆盖层中可能盖住 header 的可点区域。
  ([#5149])
- **子智能体：** `SubagentResult` 生命周期时间戳在所有写入点都使用带 UTC 的时区，
  遵循仓库统一约定，非 UTC 主机上不再写入本地挂钟时间。([#5153])
- **浏览器：** 后台 live-frame 调度任务保持强引用，GC 不再因回收任务而丢失其
  `finally` 中的 pending guard 清理，Browser Live 视图不再静默停止刷新。([#5155])
- **运行时：** 同一 LangChain run id 的重复 `on_llm_end` 回调只持久化一条
  `llm.ai.response` 事件（重放的 usage 按生成位置合并，首个回调为准），provider
  重发带回 usage 的回调时，追加式消息 API 不再返回重复响应。([#5187])
- **运行时：** completion hook 或任务停止扇出内抛出的取消会先让终态收尾完成——
  扩展 observer 得以运行、流的 END 标记得以发布——然后再重新抛出中断；收尾尾部
  仍可被中断。([#5191])
- **模型：** 被取消的 LLM 调用会释放其持有的熔断器恢复探测（覆盖 provider 执行、
  并发准入与退避），取消后同中间件的后续调用不再看到 `CircuitBreakerOpen`；探测
  所有权按每次调用的 token 加围栏，取消较旧的调用不会释放其他调用的探测。([#5197])
- **运行时：** 内嵌 `DeerFlowClient` 的图缓存在任何授权模式下都按生效用户建立键，
  并在运行时上下文中落实同一用户，顺序复用于不同用户时不再提供用其他用户的 prompt
  与工作区状态装配的图。([#5206])
- **运行时：** 被取消的工作区变更快照捕获会排空已在运行的扫描并清理该 run 的文本
  缓存，不再泄漏 `deerflow-workspace-changes-*` 目录；仅元数据的捕获则立即传播
  取消，不再等待扫描完成。([#5232]、[#5234])
- **持久化：** Gateway 启动时容忍数据库已被迁移到经明确评审的更新版本
  （`0019_thread_incarnations`），使部署更新后仍可回滚到本镜像；其他未知版本、
  空版本表与多行版本表仍然快速失败。([#5219])
- **社区工具：** Tavily Extract 结果缺少 `title` 时回退到结果 URL 或请求 URL 作为
  展示标题，不再因 `KeyError` 丢弃可用页面内容。([#5280])
- **上传：** 上传文档的大纲排除围栏代码块，代码注释与围栏内的粗体示例不再挤占
  50 条标题预算中的真实章节。([#5281])
- **子智能体：** 压缩之后，委派账本会区分“执行完成”与“任务验收”，并保留已完成
  子智能体未满足与未验证验收标准的有界示例，主智能体会修复剩余缺口，而不是把已完成
  的结果当作全部完成。([#5287])
- **开发：** `_pick_python()` 通过 `/usr/bin/env` 校验解释器候选，与前端实际的
  启动方式保持一致；在 Microsoft Store Python 桩能通过 Bash 探测却无法通过
  `env` 的 Windows 上，`make dev` 不再无法启动前端。([#5181])

### 性能优化

- **运行时：** 为 `MemoryRunStore` 按 `thread_id`、`MemoryRunEventStore` 事件按
  `run_id` 建立索引，避免 O(n) 扫描。([#3562]、[#3686])
- **子智能体：** 通过 seen-id 集合对流式 AI 消息去重（O(n²) -> O(n)）。([#3687])
- **沙箱：** `LocalSandbox` 的路径改写正则与本地路径脱敏模式改为按实例缓存，不再
  每次搜索命中都重新编译。([#3648]、[#3713])
- **消息：** 按组为工具调用结果建立索引。([#4411])
- **前端：** 流式渲染按帧预算合并，而非逐 chunk 渲染。([#4425])
- **前端：** 不再在每个流式 chunk 上重新推导消息内容。([#4441])
- **沙箱：** `read_file` 只从沙箱读取请求的行范围，不再先获取整个文件。([#3824])
- **浏览器：** Browser Live 进度帧改用 JPEG 编码，减小传输负载。([#4836])
- **中间件：** 通过 `wrap_model_call` 注入 `view_image` 内容，而非使用进入 checkpoint
  的隐藏消息，避免每张已查看图片最多 20 MB 的 base64 数据同时存在于两个
  checkpoint 中，也避免中断的 run 遗留该 payload。([#5014])
- **前端：** 在流式 chunk 之间缓存已稳定消息的 copy-data 推导结果，不再让每个
  chunk 都为每条已稳定消息重新计算 toolbar/copy 文本。([#5095])
- **运行时：** 限制终态 run 结束后的 Gateway 内存，阻止 GC 后的低水位随已完成
  session 持续上升。([#5112])
- **前端：** 聊天流改为请求 `messages-tuple` + `updates` + `custom`，不再请求完整
  的 `values` 状态快照——重传的历史 `values` 消息约占 SSE 负载的 75%——在本地把
  reducer 事件折叠进渲染状态，完整快照仅保留用于回放缺口恢复。([#5159])

### 安全

- **技能：** 修复公共技能审查门禁中文件可绕过 SkillScan 的缺口。审查分析器此前只把解码为
  文本的文件交给 SkillScan，可执行二进制文件和嵌套压缩包从未被检查；豁免了任意层级
  `evals/fixtures/` 目录下的所有文件；重复的压缩包成员或仅大小写不同的文件名会在扫描前静默
  覆盖先前的文件。现在 SkillScan 会逐字节接收每个文件，仅 eval fixture 的 `SKILL.md` 样本
  仍被豁免，路径冲突会将审查标记为不完整。SkillScan 此前还会跳过含有 NUL 或非 UTF-8 字节
  的代码文件，注释中的一个字节就能让反弹 shell 躲过审查门禁，NUL 字节也会让安装时的静态
  分析被跳过。此类文件现在会报告 `package-undecodable-script` 并照常分析，`CRITICAL`
  命中仍会拦截。SkillScan 的 Mach-O 检测遗漏了安装器会拦截的 32 位小端和 fat 变体；安装器、
  导出校验与 SkillScan 现在共用同一份代码文件与可执行文件魔数定义。审查快照为二进制文件
  新增 `content_base64` 字段。([#5431])
- **提示词注入：** 新增输入净化中间件防御提示词注入，输入护栏中伪造的框架标签会
  被拦截，系统上下文以 `SystemMessage` 注入以隔离角色。([#3662]、[#4155]、[#3661])
- **提示词注入：** 对渲染进模型 prompt 的不可信内容进行 HTML 转义——记忆事实与摘
  要、`SOUL.md`、子智能体描述、技能元数据，以及记忆更新 prompt 中的会话块——并中
  和 `web_capture` 工具结果中的提示词注入标签。([#4028]、[#4119]、[#4137]、[#4157]
  、[#4162]、[#4099]、[#4060]、[#4097]、[#4128])
- **prompt-injection：**对 MindIE 工具响应框架进行转义。该 provider 的
   `_fix_messages` 在把工具调用名称与参数渲染进
   `<tool_call>` / `<function=...>` 标签前会对其进行转义，但把 `ToolMessage`
  包进 `<tool_response>` 的姊妹路径却原样传递文本——而该输出到达时大体未经净化，
  因为工具结果净化器只覆盖其允许列表中的远程内容工具（`web_fetch`、
  `web_search`、`image_search`、`web_capture`），并有意不处理本地
   `bash` / `read_file` 输出以及名称不同的 MCP 工具。因此 `read_file` 结果中一
  个字面的 `<tool_response>` 会提前闭合框架，其后的一切都以仿佛位于工具响应之
  外的方式呈现给 MindIE 模型，于是埋在不可信文件中的负载可以伪造
   `<system-reminder>`。内容现在用 `quote=False` 做 HTML 转义，与工具调用路径
  一致；模型仍会将实体解码回来，因此只有框架受到保护，合法结果的理解方式与之前
  完全一致。([#4253])

- **提示词注入：** 修复两处输入净化绕过。`hide_from_ui` 与人类消息上的
  `name="summary"` 会让 `is_genuine_user_message` 认定该消息由框架写入，从而完全跳
  过净化；现在携带这两者的不可信 run 输入与线程状态写入会在服务端被标记并照常净化，
  调用方再也无法把原样的 `<system-reminder>` 放到 user-input 边界标记之外——而主智能
  体 prompt 正是把边界外的内容声明为可信的框架数据。标记本身会被保留，因此仅用
  `hide_from_ui` 来不显示在对话记录中的消息——引用的会话上下文、sidecar 上下文、保存
  智能体命令、HumanInputCard 回复——行为不变，受信任的内部启动路径也不受影响。净化范围也从"仅最新一轮"扩大到*每一条*真实用户消息：该变换只作用于单次请
  求，因此仅处理最后一轮只能让载荷在一次模型调用中失效，下一轮起就会被原样回放。
  ([#5375])
- **机密：** 从技能环境中清除继承来的密钥环境变量（`MYSQL_PWD`、`REDISCLI_AUTH`
  、缩写形式的 `*_PASS` 与 Postgres 的 `PGPASSFILE`）；请求作用域的密钥对斜杠激
  活与自主调用的技能都会绑定。([#4018]、[#4026]、[#3871]、[#3938])
- **web_fetch：** 针对自托管 provider 的 SSRF 防护。([#3942])
- **护栏：** 空的 allowlist 现在会拒绝所有工具，而非放行（fail open）。([#4067])
- **鉴权：** 全局技能管理接口现在要求管理员权限；旧版 skills 挂载按用户可见性门
  控；artifact 遵循受信任的 `owner-user-id` header；受信任的鉴权主体透传到运行时
  。([#3855]、[#3985]、[#3982]、[#4203])
- **认证：** 在 access-token 生命周期内持久化 `csrf_token` cookie。([#3872])
- **存储：** 不再在 checkpoint 状态中持久化 base64 图片数据。([#4140])
- **MCP：** 拒绝 run metadata 中的旧版 MCP 凭据。([#4448])
- **MCP：** 在配置 API 中限制 stdio launcher 参数与环境变量，防止 allowlist 中的
  `npx`/`uvx` 注册被参数或环境变量转化为任意代码执行。([#4617])
- **认证：** 加固登录后 `next` 路径校验。([#4587])
- **运行时：** 在智能体、上传、ThreadData、记忆与技能中遵循 LangGraph Server 的
  已认证用户身份，并拒绝客户端提供的身份字段。([#4538])
- **前端：** 分离 origin 部署中，模型、工作区变更和 range artifact 请求会发送 session cookie。([#4827])
- **前端：** 恢复自定义 Streamdown rehype 链的净化，artifact Markdown 与记忆设置
  摘要不再能渲染 `javascript:` 链接或 `on*` handler 等恶意 HTML。([#4987])
- **技能：** 投影技能文件改为复制而非 hardlink，沙箱写入不能再修改规范来源；所有
  平台（含 Windows）遇到漂移的投影命名空间都会 fail closed。([#4825]、[#4830])
- **脚本：** support bundle 中任意位置的 secret-shaped key（如 `db_pass`、
  `signing_key`）都会脱敏。([#4242])
- **沙箱：** MCP 来源的工具结果现在会通过与内置网络工具相同的信任边界进行净化，
  恶意或被攻陷的 MCP server 无法再向模型传入伪造的 `<system-reminder>` 或用户输入
  边界标签。([#4839])
- **沙箱：** 加固本地 Docker sandbox container：sandbox host 非 loopback 时，
  发布端口默认绑定 Docker bridge gateway 而非 `0.0.0.0`
  （`DEER_FLOW_SANDBOX_BIND_HOST=0.0.0.0` 可恢复广泛绑定）；使用 Docker 默认
  seccomp profile 替代无条件 `seccomp=unconfined`
  （`DEER_FLOW_SANDBOX_SECCOMP_UNCONFINED=1` 可重新启用）；container 还会丢弃
  所有 capability、启用 `no-new-privileges` 并使用有界资源。([#4986])
- **鉴权：** 在无状态 stream/wait endpoint 上强制 run-create 权限
  （`runs:create`）；创建、更新、恢复和手动触发定时任务 mutation 时，同时要求
  `threads:write` 与 `runs:create`。([#5030])
- **鉴权：** 复用持久化 sandbox 前重新检查授权策略，使被撤销的
  `sandbox:execute` grant 在下一次 sandbox-backed 回合立即生效，而不会随缓存的
  sandbox 继续存活。([#5006])
- **技能：** 在 sandbox 文件系统层强制 Custom Agent 技能 allowlist：显式 `skills`
  策略会生成签名的按用户/会话技能视图，带 shell 或文件工具的 Custom Agent 不再能
  读取策略排除的技能。([#5077])
- **run：** GET stream join 上的取消/回滚 action 现在返回
  `405 Method Not Allowed`——取消后继续 stream 应使用 POST——关闭 safe method 上
  被 CSRF middleware 有意豁免的状态变更；不带 action 的 GET join 保持不变。
  ([#5092])
- **Lark：** Windows 上的 Lark CLI 凭据目录强制私有 ACL（仅 Gateway SID 的受保护
  DACL、拒绝 reparse point、基于句柄的遍历），把 POSIX `0700`/`0600` 的保密性
  契约扩展到继承授权、junction 重定向、硬链接别名与 TOCTOU 替换等场景。([#5141])
- **沙箱：** 沙箱子进程环境会清除 `SSH_AUTH_SOCK`——继承宿主机 ssh-agent socket
  会让沙箱内代码用智能体持有的所有密钥签名与认证——除非技能通过 required-secrets
  显式声明。([#5145])
- **Artifact：** XML 产物现在与 HTML、SVG 一样以下载附件形式返回。
  `GET /api/threads/{id}/artifacts/{path}` 此前会在应用源内联渲染 `.xml`、`.xsl`、
  `.rdf` 文件（以及宿主 MIME 数据库映射为 `+xml` 的 `.rss` 等类型），被 prompt
  注入的智能体写出带 XHTML 命名空间 `<script>` 的 XML 后，用户从聊天链接打开即可
  以其会话调用 API。所有 XML MIME 类型（`text/xml`、`application/xml`、`text/xsl`
  及任意 `+xml` 子类型）现均视为主动内容，`.skill` 归档成员同样适用；Artifact
  面板仍通过 Range 请求预览 XML。([#5353])

### 文档

- **文档：** 说明生产 Docker 下 `LocalSandboxProvider` 如何解析
  `sandbox.mounts[].host_path`，并给出 Gateway bind-mount 与配置示例。([#3833])
- **文档：** 说明 Crawl4AI >= 0.9 需要 bearer token。([#4518])
- **文档：** 记录 GitHub 入站去重 TTL 语义及不会被去重的重投递，并收紧测试。([#4274])
- **文档：** 更新智能体 `AGENTS.md` 与 `ARCHITECTURE.md` 指南。([#4817])
- **文档：** 新增 Honcho 记忆后端专门指南，并在 README 加入长期记忆入口。([#4822])
- **文档：** 自定义智能体文档与 API 对齐（中英文 agents / threads / lead-agent
  页面）：必填的 ASCII `name` 请求字段、小写存储、`/api/agents/check` 的名称可用
  性行为，以及不再声称从 `display_name` 自动派生 slug。([#4944])
- **文档：** 将子 Agent 文档重构为中英文各十一章的用户手册（`harness/subagents/`）：
  概念、快速上手、目录、委派用法、结果与验收、限制与容量、沙箱与隔离、可观测性、
  按症状排查、开发者集成，以及附带 2026 年 6 月至 9 月变更记录的参考附录。原单页
  成为该章节的索引页，指向该页面的已有链接保持有效；指向旧页面小节锚点的深链接
  会落到索引页。([#5761])
- **文档：** 新增中英文扩展开发手册（`harness/extensions/`），覆盖
  `deerflow-extension-api` 0.2.1 契约：何时编写扩展、快速上手、运行时模型、中间件
  放置位置、生命周期与观察者、服务与路由、运行证据读取器、扩展运维、按错误信息排查，
  以及列出全部公开名称和契约版本历史的参考章节。同时修正 `AGENTS.md` 中对贡献类型
  和运行证据元数据脱敏的过时描述。([#5769])

### 内部改进

- **测试：** 前端单元测试迁移到 rstest，并在 DOM 环境运行 hook 级测试。([#3703]、[#4453])
- **测试：** live client 测试要求显式 opt-in。([#4482])
- **测试：** LLM 错误测试替身不再复用共享 `FakeError`。([#4744])
- **测试：** 工具输出测试用自构造失败条件替代魔法不可写绝对路径。([#4722])
- **测试：** 新增多回合消息流图集成不变量测试。([#3708])
- **测试：** 使用 Monocle Test Tools 新增 trace 行为测试，校验路由、工具调用和 token/时长成本。([#4025])
- **测试：** 覆盖 MCP 层中被动技能的工具可见性。([#4247])
- **测试：** 为感知租约的孤儿恢复增加 SQL 与并发 reconciler 覆盖。([#4427])
- **测试：** 恢复 memory updater 回归测试。([#4490])
- **测试：** 锁定 Gateway offline banner 的 POST logout 行为。([#4506])
- **测试：** 在 SkillScan 测试中记录已知 instance-client 假阴性。([#4644])
- **重构：** 抽取并测试前端 placeholder 检测工具。([#3783])
- **重构：** 合并 E2B client 生命周期 helper，并在 warm-pool 淘汰时复用 kill helper。([#4262]、[#4298])
- **重构：** 命名 E2B capacity ledger 的 meta-field 数量，使 admission offset 明确。([#4764])
- **开发：** blocking-IO detector 的调用图追踪 self/cls 属性链和本地别名。([#4200])
- **CI：** 发布 lark-cli-init 与 lark-broker 镜像。([#4558])
- **开发：** host 侧 pnpm 调用统一经带 Corepack fallback 的 runner。([#4405])
- **基准：** 新增隔离的 checkpoint channel-mode 基准，对比 `full` 与 `delta` 的延迟、存储和回放。([#4395])
- **deps：** 升级 `cryptography` 49.0.0 -> 50.0.0、`postcss` 8.4.31 -> 8.5.25、
  `h2` 4.3.0 -> 4.4.1、`langgraph-checkpoint-sqlite` 和
  `langgraph-checkpoint-postgres` 3.1.0 -> 3.1.1、`nanoid` 5.1.6 -> 5.1.16、
  `h3` 1.15.6 -> 1.15.9，以及 `next` 16.2.11 -> 16.3.3。其中 `next` 的升级修复
  了两条未经身份验证的远程代码执行公告，一条位于 Image Optimization API 的
  AVIF 路径，一条影响部署在 Windows 上的服务器；
  `h3` 则阻止经过双重编码的 `.` 段越出静态路由目录。
  ([#4211], [#4681], [#4683], [#4737], [#4738], [#4747], [#4748], [#5377])

- **依赖：** 升级 `cryptography` 49.0.0 -> 50.0.0、`postcss` 8.4.31 -> 8.5.25、
  `h2` 4.3.0 -> 4.4.1、两个 `langgraph-checkpoint-*` 3.1.0 -> 3.1.1，以及
  `nanoid` 5.1.6 -> 5.1.16。([#4681]、[#4683]、[#4737]、[#4738]、[#4747]、[#4748])
- **基准：** 在 `backend/scripts/benchmark/deermem_eviction/` 下新增可复现的混合
  memory eviction 评测，为 #4789 策略提供按构造实现 blind 的确定性 grader。
  ([#4810])
- **基准：** 在 checkpoint benchmark 中同时测量 Postgres checkpoint/blob/write
  的存储增长，并与内存和 SQLite 对照。([#5051])
- **测试：** 将 `tests/blocking_io/` 从 `make test` 中排除；专用的
  `make test-blocking-io` suite（及其 CI workflow）仍是该目录的 owner。([#5105])
- **重构：** 在五个远程 sandbox provider 间共享 sandbox identity 推导和 acquire
  serialization（RFC #4741），替换五张会随进程生命周期无限增长的 provider 专用
  lock table；每个 provider 的 golden vector 保证推导出的 id 逐字节一致。([#5089])
- **CI：** 后端单元测试 workflow 拆分为四个并行分片——各自独占 runner 与隔离的
  Postgres/Redis——使用 `pytest-split` 与提交的时长基线，基线缺失时直接失败；
  `make test` 仍是完整的离线套件入口。([#5137])
- **开发：** Playwright `webServer` 的 Next.js 改经 `pnpm exec` 启动，Windows 的
  E2E 运行可解析平台对应的包二进制，不再因无扩展名的 POSIX shim 失败。([#5185])
- **测试：** Windows 上跳过 POSIX mode-bit 技能权限断言（`chmod` 契约在该平台不可
  观测），使 Windows 贡献者可以获得绿色的后端套件基线。([#5244])
- **测试：** 针对空技能目录固定 composer 技能建议的行为（RFC #4063 Phase 4）：`skills`
  策略不允许任何技能的调用方——或没有任何技能的全新安装——会从 `GET /api/skills` 得到
  `[]`，此时 composer 必须降级为仅含内置命令的下拉框，而不是损坏或彻底消失。新增测试
  驱动 matcher 并真实挂载 `InputBox`：输入 `/` 时恰好列出内置命令，输入无匹配的查询时
  不渲染列表框。没有生产代码改动；已审计全部四处 `useSkills()` 消费方，均能优雅降级。
  ([#5490])

## [2.0.0] — 2026-06-15

DeerFlow 2.0 是围绕"超级智能体"框架的彻底重写，核心包含子智能体、持久化记忆、
沙箱执行以及可扩展的技能（Skill）/工具系统。本版本与 1.x 系列**没有共享代码**，
原有的 Deep Research 框架仍在
[`main-1.x` 分支](https://github.com/bytedance/deer-flow/tree/main-1.x)上维护。

本次发布关闭了
[2.0.0 里程碑](https://github.com/bytedance/deer-flow/milestone/1)，
自首个 2.0 里程碑标签以来累计合并 **180 个 Pull Request**。

### ⚠ 不兼容变更（Breaking Changes）

- **harness：** 从 `RunStore` 重新加载历史 run，并持久化"已中断（interrupted）"
  状态。run 的取消 / 多任务调度语义现在要求拥有该 run 的 worker 上具备可用的
  RunStore；跨 worker 的取消请求将返回 `409`，不再静默"伪成功"。([#2932])

### 新增

#### 智能体与运行时
- **智能体：** 自定义智能体支持自我更新，并按用户隔离 —— 智能体可在普通对话中
  持久化对自身 `SOUL.md` / `config.yaml` 的修改。([#2713])
- **循环检测：** 支持配置开关，并可按工具维度覆盖触发频率。([#2586]、[#2711])
- **循环检测：** 警告注入延后执行，避免与工具调用生命周期错位。([#2752])
- **运行：** 将 `model_name` 从 gateway 请求一直透传到运行时与持久化层（SQLite
  存储）。([#2775])
- **子智能体：** 通过终态任务事件，把子智能体的 token 用量流式上报到 header。
  ([#2882])
- **记忆：** 新增 `memory.token_counting` 配置，支持在受限网络环境下禁用
  tiktoken。([#3465])
- **建议：** AI 追问（follow-up）建议改为可选。([#3591])

#### 模型与集成
- **模型：** 新增 StepFun 推理模型适配器。([#3461])
- **社区工具：** 新增 Brave Search 网络检索工具。([#3528])
- **渠道：** Discord 增加"仅响应 mention"模式、话题路由（thread routing）以及
  正在输入指示。([#2842])
- **IM：** 新增"用户自有 IM 渠道连接"——用户可以在运营方配置的 bot 之上，绑定
  自己的 Slack / Telegram / Discord / 飞书 / 钉钉 / 微信 / 企业微信 账号。
  ([#3487])
- **模型：** 新增 MiMo 推理内容（reasoning content）的补丁支持。([#3298])
- **模型：** 新增 MiniMax provider，用于图像 / 视频 / 播客类技能，并新增"音乐
  生成"技能。([#3437])
- **社区工具：** 新增 SearXNG 与 Browserless 的网络检索 / 抓取工具。([#3451])
- **社区工具：** 为 `image_search` 新增 Serper Google 图片 provider。([#3575])
- **渠道：** Telegram 智能体回复改为就地编辑占位消息的方式流式输出。([#3534])

#### 可观测性
- **追踪：** LangGraph 追踪名设置为 `lead_agent`（自定义智能体则使用其
  `agent_name`），让 Langfuse / LangSmith 中的 trace 更清晰。([#3101])
- **前端：** 优化 token 用量的展示模式。([#2329])
- **默认值：** 默认开启 token 用量统计。([#2841])
- **默认值：** 提高默认的上下文摘要触发阈值。([#3174])
- **追踪：** 把子智能体的 span 归属到父线程的 Langfuse trace 上。([#3611])

#### 技能
- **技能：** 新增 `blocking-io-guard` 技能，用于阻塞 IO 排查与运行时锚点。
  ([#3503])
- **技能：** 新增面向维护者的 issue 与 PR 工作流技能。([#3554])
- **技能：** 增强维护者编排（orchestrator）的评审工作流。([#3606])

### 性能优化

- **harness：** 把 thread 元数据过滤下推到 SQL，不再在 Python 侧后过滤。
  ([#2865])
- **运行时：** 为 run 增加 `thread_id` 索引，避免 `RunManager` 中的 O(n) 扫描。
  ([#3499])
- **运行时：** 为 `MemoryRunEventStore` 中的消息建立索引，避免 O(n) 扫描。
  ([#3531])
- **持久化：** 按类缓存 `Base.to_dict` 的列反射结果。([#3654])
- **沙箱：** 加快 glob/grep 遍历中的 `should_ignore_name` 判断。([#3657])

### 安全

- **上传：** 拒绝指向符号链接的上传目标。([#2623])
- **上传：** 在 Windows 上支持基于符号链接保护的安全上传。([#2794])
- **MCP：** 在 MCP 配置接口的响应中对敏感字段进行脱敏。([#2667])
- **MCP：** 加固 MCP 配置接口对异常输入的处理。([#3425])
- **认证：** 拒绝跨站点（cross-site）的认证 POST 请求。([#2740])
- **网关：** 限制 skill artifact 预览的解压上限，避免被 zip-bomb 类构造滥用。
  ([#2963])
- **沙箱：** 仅在 aio（DooD）沙箱模式下挂载宿主机的 Docker socket。([#3517])
- **沙箱：** 默认不再 bind-mount 宿主机的 CLI 认证目录。([#3521])

### 修复

#### 运行时、网关与持久化
- **运行时：** rollback 恢复的 checkpoint 现在能够覆盖更新的 checkpoint。
  ([#2582])
- **运行时：** 持久化 run 的消息摘要。([#2850])
- **运行时：** 限制 `write_file` 执行失败时上报的观测信息长度，避免失败 trace
  撑爆上下文。([#3133])
- **运行时：** 加锁保护同步单例的初始化与 reset 路径。([#3413])
- **运行时：** 为 run events 移除 PostgreSQL 上不必要的聚合
  `FOR UPDATE`。([#2962])
- **运行：** gateway 重启后从持久化存储中恢复历史 run。([#2989])
- **网关：** threads 接口返回 ISO 8601 格式的时间戳。([#2599])
- **网关：** 对已经处于 interrupted 状态的 run，cancel 接口幂等返回。
  ([#3058])
- **网关：** 将 `stream_existing_run` 拆分为按 HTTP 方法区分的多个路由，确保
  OpenAPI `operationId` 唯一。([#3228])
- **事件：** 序列化结构化的 DB event 内容。([#2762])
- **持久化：** SQLite 后端的存储统一返回带时区的时间戳。([#3130])
- **持久化：** 复用 token 用量按模型分组的 SQL 表达式。([#2910])
- **运行：** 忽略已过期的 run reconnect 冲突。([#3284])
- **nginx：** 把 CORS 策略下放到 gateway 的 allowlist，避免双重应用。
  ([#2861])
- **持久化：** 修复运行时 journal 中 run 生命周期事件的记录。([#3470])
- **网关：** 在无状态（stateless）run 接口上强制校验 thread 归属。([#3473])
- **运行时：** 通过 SSE values 事件把 interrupt 透传给 LangGraph SDK。([#3605])
- **序列化：** 从流式 values 事件中剥离 base64 图片数据。([#3631])
- **历史：** 从 REST 接口响应中剥离 base64 图片数据。([#3535])
- **网关：** token 用量归因到实际使用的模型。([#3658])

#### 智能体、子智能体与中间件
- **子智能体：** 让"子智能体超时"成为原子化的终态。([#2583])
- **子智能体：** 工具与中间件按 model 覆盖（model override）来构造。([#2641])
- **子智能体：** 把 `system_prompt` 与 skills 合并到单条 `SystemMessage`。
  ([#2701])
- **子智能体：** 子智能体与父 run 的 checkpointer 隔离。([#3559])
- **智能体：** `update_agent` 与 `setup_agent` 一致，遵循 `runtime.context` 的
  `user_id`。([#2867])
- **智能体：** 解决 `TodoMiddleware` 中 `todos` 通道的类型冲突。([#3200])
- **智能体：** 把自定义智能体路由中的阻塞文件 IO 移出事件循环。([#3457])
- **智能体：** 新智能体的 bootstrap 流程保持在用户作用域内。([#2784])
- **循环检测：** 注入 warn 时仍保持 tool-call 配对。([#2725])
- **中间件：** 同步原始 tool-call 元数据。([#2757])
- **中间件：** dangling 配对中间件正确处理非法 tool call。([#2891])
- **中间件：** 防止 todo 完成提醒消息泄漏到 IM 渠道。([#2907])
- **中间件：** 调用模型前先把 tool result 的相邻关系规范化。([#2939])
- **智能体：** `resolve_agent_dir` 要求存在 `config.yaml`，从而跳过仅含记忆的
  目录。([#3481])
- **智能体：** 在 context / configurable 间同步 `agent_name`，并拒绝空的
  soul。([#3553])
- **中间件：** 把 `UploadsMiddleware` 中的上传扫描移出事件循环。([#3311])
- **中间件：** 把记忆注入移出事件循环，避免 tiktoken 造成阻塞。([#3411])
- **中间件：** 针对非挂载型沙箱，把超限的工具输出外置到沙箱中。([#3417])
- **中间件：** 在中间件 state 中保留 sandbox reducer。([#3629])
- **子智能体：** general-purpose 的 `max_turns` 提升到 150，默认超时提升到 30
  分钟。([#3610])

#### 记忆与追踪
- **记忆：** 用常驻事件循环替换短生命周期的 `asyncio.run()`。([#2627])
- **记忆：** 队列化的 memory 更新按智能体维度隔离。([#2941])
- **记忆：** 解析被外层包裹的 memory 更新 JSON 响应。([#3252])
- **追踪：** 把 `session_id` 与 `user_id` 透传到 Langfuse trace。([#2944])
- **追踪：** 修复中文 memory trace 信息显示为 unicode 转义序列的问题。
  ([#3104])

#### 工具、沙箱与 MCP
- **MCP：** 修复 MCP 配置中列表型变量的环境变量解析。([#2556])
- **模型：** Codex 的 token 用量记录到 `usage_metadata`。([#2585])
- **沙箱：** 在 `RemoteSandboxBackend` 中补上 `list_running`。([#2716])
- **沙箱：** Windows / Git Bash 下关闭 MSYS 路径转换。([#2766])
- **沙箱：** 沙箱就绪轮询不再阻塞事件循环。([#2822])
- **沙箱：** `Sandbox` API 边界统一遵守 `/mnt/user-data` 契约。([#2881])
- **沙箱：** Provisioner 的 PVC 数据按用户隔离。([#2973])
- **沙箱：** 合并幂等的沙箱状态更新。([#3518])
- **工具：** 引入 `Runtime` 类型别名，消除 Pydantic 序列化告警。([#2774])
- **工具：** 在重入式 `get_available_tools` 调用之间保留 `tool_search` 的提升
  状态。([#2885])
- **harness：** 为同步客户端封装仅异步可用的 config 工具。([#2878])
- **harness：** 同步客户端可用所有原本仅异步的工具（统一封装）。([#2935])
- **工具检索：** 通过移除 ContextVar，可靠地隐藏延迟加载的 MCP schema。
  ([#3342])
- **检索：** 修复 DDGS 的维基百科区域处理。([#3423])
- **web_fetch：** 在受限网络环境下为 Jina reader 支持代理。([#3430])
- **沙箱：** 通过 `Command` 持久化懒加载获取到的沙箱状态。([#3464])
- **沙箱：** 修复 AIO 沙箱缓存被陈旧复用的问题。([#3494])
- **沙箱：** 在使用全新 id 重试前先创建 shell session。([#3577])
- **沙箱：** 不再把字符串字面量路径片段误判为不安全的绝对路径。([#3623])
- **沙箱：** `read_file` 命中二进制文件时返回可操作的提示信息。([#3624])
- **MCP：** 让 stdio MCP 产出的文件可通过虚拟沙箱路径解析。([#3600])
- **MCP：** 在设置页的工具列表上展示"需要管理员权限"的状态。([#3533])
- **MCP：** 新增工具缓存重置接口。([#3602])
- **上传：** 修复上传文件大小的接口契约。([#3408])

#### 技能与渠道
- **技能：** 强制校验 `allowed-tools` 元数据。([#2626])
- **技能：** 在各聊天渠道下加固 `/skill` 斜杠激活。([#3466])
- **技能：** 修复自定义 skill 安装时的权限问题。([#3241])
- **渠道：** Gateway 的命令请求需要鉴权。([#2742])
- **技能：** SKILL.md 出现 YAML 错误时，展示出错行号与引号提示。([#3335])
- **技能：** 把技能压缩包的安装移出事件循环。([#3505])
- **渠道：** 提取回复时忽略隐藏的控制消息。([#3270])
- **渠道：** 渠道重启时重新加载配置。([#3514])
- **渠道：** 暴露企业微信（WeCom）WebSocket 连接失败的信息。([#3526])
- **渠道：** Discord 上传完成后关闭文件句柄。([#3561])
- **渠道：** 用户自有 IM 消息要求绑定身份。([#3578])
- **渠道：** IM 文件与辅助命令限定在 owner 作用域内。([#3579])
- **渠道：** 以运行时的 provider 状态为权威来源。([#3580])
- **渠道：** 加固运行时凭证管理接口。([#3581])
- **渠道：** 让渠道连接流程可确定（deterministic）。([#3582])
- **渠道：** 集中各渠道共享的重试辅助逻辑。([#3583])
- **渠道：** 增加运行态的防护约束（operational guardrails）。([#3584])
- **渠道：** 按相等性（equality）退订渠道监听器。([#3608])

#### 认证
- **认证：** 用缓存响应替换 setup-status 接口的 429 限流。([#2915])
- **认证：** 自动生成的 JWT secret 持久化保存，重启后仍可用。([#2933])
- **认证：** 对齐"认证禁用（auth-disabled）"模式与 mock 历史加载行为。
  ([#3471])

#### 前端
- **前端：** 在 prod 模式下恢复 `getGatewayConfig` 的 `localhost` 兜底。
  ([#2718])
- **聊天：** 修复新会话第一条用户消息被吞掉的问题。([#2731])
- **前端：** header 总计 token 数采用后端线程级 token 用量。([#2800])
- **前端：** 异步 chat submit 完成后再清空输入框。([#2940])
- **前端：** 修复登录页闪烁与 ResizeObserver 死循环。([#2954])
- **前端：** 对恢复出的会话消息去重。([#2958])
- **前端：** 避免乐观渲染产生重复的用户消息。([#3002])
- **前端：** 流式中的 assistant 消息不再展示复制按钮。([#3176])
- **前端：** 新建 thread 后立即在侧边栏显示。([#3283])
- **前端：** 新建会话的 thread 消息相互隔离。([#3508])
- **前端：** 限制深层嵌套列表的缩进，避免渲染崩溃。([#3393]、[#3570])
- **token 用量：** token 用量按 message id 去重聚合。([#2770])
- **前端：** 剪贴板复制回退到 Streamdown。([#3397])
- **前端：** 移除用 Backspace 删除 prompt 附件的快捷键。([#3410])
- **前端：** 把记忆设置的工具栏重排为两行。([#3433])
- **建议：** 解析追问问题前先剥离内联的 `<think>` 推理内容。([#3435])
- **前端：** 追问建议被禁用时不再发起请求。([#3599])
- **前端：** 工作区会话列表在超过 50 个 thread 后分页加载。([#3485])
- **前端：** 避免长串不可断行文本导致用户消息气泡溢出。([#3488])
- **前端：** SSR 鉴权探测无法连通 gateway 时仍保持工作区可交互。([#3495])
- **前端：** 用户消息按纯文本渲染，并限制引用（blockquote）嵌套层级。
  ([#3502])
- **前端：** 删除后重置当前激活的会话。([#3519])
- **前端：** 优化移动端工作区布局。([#3646])
- **前端：** 多段（multi-part）AI 消息渲染完整内容。([#3649])

#### 构建、部署、脚本与配置
- **打包：** 新增 `postgres` extra 以支持 store / checkpointer，并完善安装
  说明。([#2584])
- **harness：** 运行时路径以项目根目录为基准解析。([#2642])
- **Docker：** 让 nginx 在每次请求时再解析 upstream 名称。([#2717])
- **Docker：** 把 Gateway 默认改为单 worker，避免多 worker 模式下出现异常。
  ([#3475])
- **脚本：** `make dev` 重启时保留 `uv` extras。([#2767]、[#2754])
- **脚本：** 停止时清理本地 nginx。([#3005])
- **部署：** 没有 `python3` 时，secret 生成回退到 `python` / `openssl`。
  ([#3074])
- **配置：** 让 reload boundary 在代码层面可发现。([#3144]、[#3153])
- **replay-e2e：** 重放 fixture 按调用方与会话作为 key。([#3453])
- **安装向导：** 更新 LLM provider 向导的默认值。([#3421])
- **配置：** 把 `config.yaml` 中为 null 的列表字段归一为空列表。([#3434])
- **脚本：** gateway reload 时排除运行时状态目录。([#3426])
- **脚本：** 在 uvicorn 的 reload-exclude 生效前先创建 backend/sandbox 目录。
  ([#3460])
- **脚本：** 修复 `make start-daemon` 之后无法用 `make stop` 正确停止
  next-server 的问题。([#3498])
- **Makefile：** 修复 per-commit hooks 的安装。([#3569])
- **replay-e2e：** 重放匹配改为按会话，而非使用当前系统 prompt。([#3436])

### 变更

- **provider（重构）：** 各 provider 间共享 assistant payload 的回放匹配逻辑。
  ([#3307])
- **lead-agent（重构）：** 把 `build_middlewares` 改为 public，去掉最后一个跨
  模块的私有导入。([#3458])
- **todo（重构）：** 移除未使用的完成提醒计数器。([#3530])

### 文档

- 补充 blocking-IO 检测的使用与维护说明。([#3233])
- 清理文档中残留的"独立 LangGraph 服务器"相关内容。([#3301])
- 在 PR 模板与 CONTRIBUTING 中补充 AI 辅助声明。([#3398])
- 补充自定义 AIO 沙箱镜像的文档。([#3548])

### 内部改进

- **开发：** 新增 async / thread 边界检测器。([#2936])
- **运行时：** 增加 lifecycle 端到端测试覆盖。([#2946])
- **Windows：** 后端 Makefile 各 target 加入 `PYTHONIOENCODING` 与
  `PYTHONUTF8`。([#3069])
- **blocking-io：** 检测器以"显式失败（fail-loud）"方式解析仓库根目录，并提供
  共享 CLI 入口。([#3512])
- **运行时：** 为 `JsonlRunEventStore` 的异步 IO 增加 Blockbuster 运行时锚点。
  ([#3313])
- **CI：** 统一 PR / issue 打标签逻辑，修复 reviewing 任务的崩溃与标签抖动。
  ([#3455])

[未发布]: https://github.com/bytedance/deer-flow/compare/v2.1.0...HEAD
[2.1.0]: https://github.com/bytedance/deer-flow/releases/tag/v2.1.0
[2.0.0]: https://github.com/bytedance/deer-flow/releases/tag/v2.0.0

[#2329]: https://github.com/bytedance/deer-flow/pull/2329
[#2556]: https://github.com/bytedance/deer-flow/pull/2556
[#2582]: https://github.com/bytedance/deer-flow/pull/2582
[#2583]: https://github.com/bytedance/deer-flow/pull/2583
[#2584]: https://github.com/bytedance/deer-flow/pull/2584
[#2585]: https://github.com/bytedance/deer-flow/pull/2585
[#2586]: https://github.com/bytedance/deer-flow/pull/2586
[#2599]: https://github.com/bytedance/deer-flow/pull/2599
[#2623]: https://github.com/bytedance/deer-flow/pull/2623
[#2626]: https://github.com/bytedance/deer-flow/pull/2626
[#2627]: https://github.com/bytedance/deer-flow/pull/2627
[#2641]: https://github.com/bytedance/deer-flow/pull/2641
[#2642]: https://github.com/bytedance/deer-flow/pull/2642
[#2667]: https://github.com/bytedance/deer-flow/pull/2667
[#2701]: https://github.com/bytedance/deer-flow/pull/2701
[#2711]: https://github.com/bytedance/deer-flow/pull/2711
[#2713]: https://github.com/bytedance/deer-flow/pull/2713
[#2716]: https://github.com/bytedance/deer-flow/pull/2716
[#2717]: https://github.com/bytedance/deer-flow/pull/2717
[#2718]: https://github.com/bytedance/deer-flow/pull/2718
[#2725]: https://github.com/bytedance/deer-flow/pull/2725
[#2731]: https://github.com/bytedance/deer-flow/pull/2731
[#2740]: https://github.com/bytedance/deer-flow/pull/2740
[#2742]: https://github.com/bytedance/deer-flow/pull/2742
[#2752]: https://github.com/bytedance/deer-flow/pull/2752
[#2754]: https://github.com/bytedance/deer-flow/pull/2754
[#2757]: https://github.com/bytedance/deer-flow/pull/2757
[#2762]: https://github.com/bytedance/deer-flow/pull/2762
[#2766]: https://github.com/bytedance/deer-flow/pull/2766
[#2767]: https://github.com/bytedance/deer-flow/pull/2767
[#2770]: https://github.com/bytedance/deer-flow/pull/2770
[#2774]: https://github.com/bytedance/deer-flow/pull/2774
[#2775]: https://github.com/bytedance/deer-flow/pull/2775
[#2784]: https://github.com/bytedance/deer-flow/pull/2784
[#2794]: https://github.com/bytedance/deer-flow/pull/2794
[#2800]: https://github.com/bytedance/deer-flow/pull/2800
[#2822]: https://github.com/bytedance/deer-flow/pull/2822
[#2841]: https://github.com/bytedance/deer-flow/pull/2841
[#2842]: https://github.com/bytedance/deer-flow/pull/2842
[#2844]: https://github.com/bytedance/deer-flow/pull/2844
[#2850]: https://github.com/bytedance/deer-flow/pull/2850
[#2861]: https://github.com/bytedance/deer-flow/pull/2861
[#2865]: https://github.com/bytedance/deer-flow/pull/2865
[#2867]: https://github.com/bytedance/deer-flow/pull/2867
[#2878]: https://github.com/bytedance/deer-flow/pull/2878
[#2881]: https://github.com/bytedance/deer-flow/pull/2881
[#2882]: https://github.com/bytedance/deer-flow/pull/2882
[#2885]: https://github.com/bytedance/deer-flow/pull/2885
[#2891]: https://github.com/bytedance/deer-flow/pull/2891
[#2907]: https://github.com/bytedance/deer-flow/pull/2907
[#2910]: https://github.com/bytedance/deer-flow/pull/2910
[#2915]: https://github.com/bytedance/deer-flow/pull/2915
[#2932]: https://github.com/bytedance/deer-flow/pull/2932
[#2933]: https://github.com/bytedance/deer-flow/pull/2933
[#2935]: https://github.com/bytedance/deer-flow/pull/2935
[#2936]: https://github.com/bytedance/deer-flow/pull/2936
[#2939]: https://github.com/bytedance/deer-flow/pull/2939
[#2940]: https://github.com/bytedance/deer-flow/pull/2940
[#2941]: https://github.com/bytedance/deer-flow/pull/2941
[#2944]: https://github.com/bytedance/deer-flow/pull/2944
[#2946]: https://github.com/bytedance/deer-flow/pull/2946
[#2954]: https://github.com/bytedance/deer-flow/pull/2954
[#2958]: https://github.com/bytedance/deer-flow/pull/2958
[#2962]: https://github.com/bytedance/deer-flow/pull/2962
[#2963]: https://github.com/bytedance/deer-flow/pull/2963
[#2973]: https://github.com/bytedance/deer-flow/pull/2973
[#2989]: https://github.com/bytedance/deer-flow/pull/2989
[#3002]: https://github.com/bytedance/deer-flow/pull/3002
[#3005]: https://github.com/bytedance/deer-flow/pull/3005
[#3033]: https://github.com/bytedance/deer-flow/pull/3033
[#3058]: https://github.com/bytedance/deer-flow/pull/3058
[#3069]: https://github.com/bytedance/deer-flow/pull/3069
[#3074]: https://github.com/bytedance/deer-flow/pull/3074
[#3101]: https://github.com/bytedance/deer-flow/pull/3101
[#3104]: https://github.com/bytedance/deer-flow/pull/3104
[#3130]: https://github.com/bytedance/deer-flow/pull/3130
[#3133]: https://github.com/bytedance/deer-flow/pull/3133
[#3144]: https://github.com/bytedance/deer-flow/pull/3144
[#3153]: https://github.com/bytedance/deer-flow/pull/3153
[#3157]: https://github.com/bytedance/deer-flow/pull/3157
[#3174]: https://github.com/bytedance/deer-flow/pull/3174
[#3176]: https://github.com/bytedance/deer-flow/pull/3176
[#3182]: https://github.com/bytedance/deer-flow/pull/3182
[#3183]: https://github.com/bytedance/deer-flow/pull/3183
[#3191]: https://github.com/bytedance/deer-flow/pull/3191
[#3200]: https://github.com/bytedance/deer-flow/pull/3200
[#3228]: https://github.com/bytedance/deer-flow/pull/3228
[#3233]: https://github.com/bytedance/deer-flow/pull/3233
[#3241]: https://github.com/bytedance/deer-flow/pull/3241
[#3252]: https://github.com/bytedance/deer-flow/pull/3252
[#3261]: https://github.com/bytedance/deer-flow/pull/3261
[#3270]: https://github.com/bytedance/deer-flow/pull/3270
[#3283]: https://github.com/bytedance/deer-flow/pull/3283
[#3284]: https://github.com/bytedance/deer-flow/pull/3284
[#3298]: https://github.com/bytedance/deer-flow/pull/3298
[#3301]: https://github.com/bytedance/deer-flow/pull/3301
[#3307]: https://github.com/bytedance/deer-flow/pull/3307
[#3311]: https://github.com/bytedance/deer-flow/pull/3311
[#3313]: https://github.com/bytedance/deer-flow/pull/3313
[#3335]: https://github.com/bytedance/deer-flow/pull/3335
[#3342]: https://github.com/bytedance/deer-flow/pull/3342
[#3377]: https://github.com/bytedance/deer-flow/pull/3377
[#3393]: https://github.com/bytedance/deer-flow/pull/3393
[#3396]: https://github.com/bytedance/deer-flow/pull/3396
[#3397]: https://github.com/bytedance/deer-flow/pull/3397
[#3398]: https://github.com/bytedance/deer-flow/pull/3398
[#3408]: https://github.com/bytedance/deer-flow/pull/3408
[#3410]: https://github.com/bytedance/deer-flow/pull/3410
[#3411]: https://github.com/bytedance/deer-flow/pull/3411
[#3412]: https://github.com/bytedance/deer-flow/pull/3412
[#3413]: https://github.com/bytedance/deer-flow/pull/3413
[#3417]: https://github.com/bytedance/deer-flow/pull/3417
[#3421]: https://github.com/bytedance/deer-flow/pull/3421
[#3423]: https://github.com/bytedance/deer-flow/pull/3423
[#3425]: https://github.com/bytedance/deer-flow/pull/3425
[#3426]: https://github.com/bytedance/deer-flow/pull/3426
[#3428]: https://github.com/bytedance/deer-flow/pull/3428
[#3430]: https://github.com/bytedance/deer-flow/pull/3430
[#3433]: https://github.com/bytedance/deer-flow/pull/3433
[#3434]: https://github.com/bytedance/deer-flow/pull/3434
[#3435]: https://github.com/bytedance/deer-flow/pull/3435
[#3436]: https://github.com/bytedance/deer-flow/pull/3436
[#3437]: https://github.com/bytedance/deer-flow/pull/3437
[#3442]: https://github.com/bytedance/deer-flow/pull/3442
[#3451]: https://github.com/bytedance/deer-flow/pull/3451
[#3453]: https://github.com/bytedance/deer-flow/pull/3453
[#3455]: https://github.com/bytedance/deer-flow/pull/3455
[#3457]: https://github.com/bytedance/deer-flow/pull/3457
[#3458]: https://github.com/bytedance/deer-flow/pull/3458
[#3460]: https://github.com/bytedance/deer-flow/pull/3460
[#3461]: https://github.com/bytedance/deer-flow/pull/3461
[#3464]: https://github.com/bytedance/deer-flow/pull/3464
[#3465]: https://github.com/bytedance/deer-flow/pull/3465
[#3466]: https://github.com/bytedance/deer-flow/pull/3466
[#3470]: https://github.com/bytedance/deer-flow/pull/3470
[#3471]: https://github.com/bytedance/deer-flow/pull/3471
[#3473]: https://github.com/bytedance/deer-flow/pull/3473
[#3475]: https://github.com/bytedance/deer-flow/pull/3475
[#3481]: https://github.com/bytedance/deer-flow/pull/3481
[#3485]: https://github.com/bytedance/deer-flow/pull/3485
[#3487]: https://github.com/bytedance/deer-flow/pull/3487
[#3488]: https://github.com/bytedance/deer-flow/pull/3488
[#3494]: https://github.com/bytedance/deer-flow/pull/3494
[#3495]: https://github.com/bytedance/deer-flow/pull/3495
[#3498]: https://github.com/bytedance/deer-flow/pull/3498
[#3499]: https://github.com/bytedance/deer-flow/pull/3499
[#3502]: https://github.com/bytedance/deer-flow/pull/3502
[#3503]: https://github.com/bytedance/deer-flow/pull/3503
[#3505]: https://github.com/bytedance/deer-flow/pull/3505
[#3506]: https://github.com/bytedance/deer-flow/pull/3506
[#3508]: https://github.com/bytedance/deer-flow/pull/3508
[#3512]: https://github.com/bytedance/deer-flow/pull/3512
[#3514]: https://github.com/bytedance/deer-flow/pull/3514
[#3517]: https://github.com/bytedance/deer-flow/pull/3517
[#3518]: https://github.com/bytedance/deer-flow/pull/3518
[#3519]: https://github.com/bytedance/deer-flow/pull/3519
[#3521]: https://github.com/bytedance/deer-flow/pull/3521
[#3526]: https://github.com/bytedance/deer-flow/pull/3526
[#3528]: https://github.com/bytedance/deer-flow/pull/3528
[#3530]: https://github.com/bytedance/deer-flow/pull/3530
[#3531]: https://github.com/bytedance/deer-flow/pull/3531
[#3533]: https://github.com/bytedance/deer-flow/pull/3533
[#3534]: https://github.com/bytedance/deer-flow/pull/3534
[#3535]: https://github.com/bytedance/deer-flow/pull/3535
[#3548]: https://github.com/bytedance/deer-flow/pull/3548
[#3551]: https://github.com/bytedance/deer-flow/pull/3551
[#3553]: https://github.com/bytedance/deer-flow/pull/3553
[#3554]: https://github.com/bytedance/deer-flow/pull/3554
[#3556]: https://github.com/bytedance/deer-flow/pull/3556
[#3557]: https://github.com/bytedance/deer-flow/pull/3557
[#3559]: https://github.com/bytedance/deer-flow/pull/3559
[#3561]: https://github.com/bytedance/deer-flow/pull/3561
[#3562]: https://github.com/bytedance/deer-flow/pull/3562
[#3563]: https://github.com/bytedance/deer-flow/pull/3563
[#3565]: https://github.com/bytedance/deer-flow/pull/3565
[#3566]: https://github.com/bytedance/deer-flow/pull/3566
[#3569]: https://github.com/bytedance/deer-flow/pull/3569
[#3570]: https://github.com/bytedance/deer-flow/pull/3570
[#3573]: https://github.com/bytedance/deer-flow/pull/3573
[#3575]: https://github.com/bytedance/deer-flow/pull/3575
[#3577]: https://github.com/bytedance/deer-flow/pull/3577
[#3578]: https://github.com/bytedance/deer-flow/pull/3578
[#3579]: https://github.com/bytedance/deer-flow/pull/3579
[#3580]: https://github.com/bytedance/deer-flow/pull/3580
[#3581]: https://github.com/bytedance/deer-flow/pull/3581
[#3582]: https://github.com/bytedance/deer-flow/pull/3582
[#3583]: https://github.com/bytedance/deer-flow/pull/3583
[#3584]: https://github.com/bytedance/deer-flow/pull/3584
[#3585]: https://github.com/bytedance/deer-flow/pull/3585
[#3590]: https://github.com/bytedance/deer-flow/pull/3590
[#3591]: https://github.com/bytedance/deer-flow/pull/3591
[#3592]: https://github.com/bytedance/deer-flow/pull/3592
[#3599]: https://github.com/bytedance/deer-flow/pull/3599
[#3600]: https://github.com/bytedance/deer-flow/pull/3600
[#3601]: https://github.com/bytedance/deer-flow/pull/3601
[#3602]: https://github.com/bytedance/deer-flow/pull/3602
[#3605]: https://github.com/bytedance/deer-flow/pull/3605
[#3606]: https://github.com/bytedance/deer-flow/pull/3606
[#3608]: https://github.com/bytedance/deer-flow/pull/3608
[#3610]: https://github.com/bytedance/deer-flow/pull/3610
[#3611]: https://github.com/bytedance/deer-flow/pull/3611
[#3623]: https://github.com/bytedance/deer-flow/pull/3623
[#3624]: https://github.com/bytedance/deer-flow/pull/3624
[#3627]: https://github.com/bytedance/deer-flow/pull/3627
[#3629]: https://github.com/bytedance/deer-flow/pull/3629
[#3631]: https://github.com/bytedance/deer-flow/pull/3631
[#3637]: https://github.com/bytedance/deer-flow/pull/3637
[#3644]: https://github.com/bytedance/deer-flow/pull/3644
[#3646]: https://github.com/bytedance/deer-flow/pull/3646
[#3648]: https://github.com/bytedance/deer-flow/pull/3648
[#3649]: https://github.com/bytedance/deer-flow/pull/3649
[#3651]: https://github.com/bytedance/deer-flow/pull/3651
[#3654]: https://github.com/bytedance/deer-flow/pull/3654
[#3657]: https://github.com/bytedance/deer-flow/pull/3657
[#3658]: https://github.com/bytedance/deer-flow/pull/3658
[#3661]: https://github.com/bytedance/deer-flow/pull/3661
[#3662]: https://github.com/bytedance/deer-flow/pull/3662
[#3663]: https://github.com/bytedance/deer-flow/pull/3663
[#3665]: https://github.com/bytedance/deer-flow/pull/3665
[#3673]: https://github.com/bytedance/deer-flow/pull/3673
[#3674]: https://github.com/bytedance/deer-flow/pull/3674
[#3675]: https://github.com/bytedance/deer-flow/pull/3675
[#3685]: https://github.com/bytedance/deer-flow/pull/3685
[#3686]: https://github.com/bytedance/deer-flow/pull/3686
[#3687]: https://github.com/bytedance/deer-flow/pull/3687
[#3698]: https://github.com/bytedance/deer-flow/pull/3698
[#3703]: https://github.com/bytedance/deer-flow/pull/3703
[#3708]: https://github.com/bytedance/deer-flow/pull/3708
[#3709]: https://github.com/bytedance/deer-flow/pull/3709
[#3711]: https://github.com/bytedance/deer-flow/pull/3711
[#3713]: https://github.com/bytedance/deer-flow/pull/3713
[#3714]: https://github.com/bytedance/deer-flow/pull/3714
[#3718]: https://github.com/bytedance/deer-flow/pull/3718
[#3719]: https://github.com/bytedance/deer-flow/pull/3719
[#3729]: https://github.com/bytedance/deer-flow/pull/3729
[#3730]: https://github.com/bytedance/deer-flow/pull/3730
[#3733]: https://github.com/bytedance/deer-flow/pull/3733
[#3740]: https://github.com/bytedance/deer-flow/pull/3740
[#3753]: https://github.com/bytedance/deer-flow/pull/3753
[#3760]: https://github.com/bytedance/deer-flow/pull/3760
[#3764]: https://github.com/bytedance/deer-flow/pull/3764
[#3768]: https://github.com/bytedance/deer-flow/pull/3768
[#3769]: https://github.com/bytedance/deer-flow/pull/3769
[#3770]: https://github.com/bytedance/deer-flow/pull/3770
[#3772]: https://github.com/bytedance/deer-flow/pull/3772
[#3775]: https://github.com/bytedance/deer-flow/pull/3775
[#3783]: https://github.com/bytedance/deer-flow/pull/3783
[#3786]: https://github.com/bytedance/deer-flow/pull/3786
[#3790]: https://github.com/bytedance/deer-flow/pull/3790
[#3791]: https://github.com/bytedance/deer-flow/pull/3791
[#3794]: https://github.com/bytedance/deer-flow/pull/3794
[#3797]: https://github.com/bytedance/deer-flow/pull/3797
[#3800]: https://github.com/bytedance/deer-flow/pull/3800
[#3809]: https://github.com/bytedance/deer-flow/pull/3809
[#3810]: https://github.com/bytedance/deer-flow/pull/3810
[#3812]: https://github.com/bytedance/deer-flow/pull/3812
[#3821]: https://github.com/bytedance/deer-flow/pull/3821
[#3823]: https://github.com/bytedance/deer-flow/commit/a0d9744d5af14c520efdb45a2988691d59ef246e
[#3824]: https://github.com/bytedance/deer-flow/commit/904cee4a7248dcd3e57de9b56677bb1386e0fcbb
[#3826]: https://github.com/bytedance/deer-flow/pull/3826
[#3828]: https://github.com/bytedance/deer-flow/pull/3828
[#3833]: https://github.com/bytedance/deer-flow/pull/3833
[#3837]: https://github.com/bytedance/deer-flow/pull/3837
[#3839]: https://github.com/bytedance/deer-flow/pull/3839
[#3843]: https://github.com/bytedance/deer-flow/pull/3843
[#3845]: https://github.com/bytedance/deer-flow/pull/3845
[#3854]: https://github.com/bytedance/deer-flow/pull/3854
[#3855]: https://github.com/bytedance/deer-flow/pull/3855
[#3856]: https://github.com/bytedance/deer-flow/pull/3856
[#3858]: https://github.com/bytedance/deer-flow/pull/3858
[#3860]: https://github.com/bytedance/deer-flow/pull/3860
[#3866]: https://github.com/bytedance/deer-flow/pull/3866
[#3869]: https://github.com/bytedance/deer-flow/pull/3869
[#3870]: https://github.com/bytedance/deer-flow/pull/3870
[#3871]: https://github.com/bytedance/deer-flow/pull/3871
[#3872]: https://github.com/bytedance/deer-flow/pull/3872
[#3874]: https://github.com/bytedance/deer-flow/pull/3874
[#3877]: https://github.com/bytedance/deer-flow/pull/3877
[#3878]: https://github.com/bytedance/deer-flow/pull/3878
[#3880]: https://github.com/bytedance/deer-flow/pull/3880
[#3881]: https://github.com/bytedance/deer-flow/pull/3881
[#3883]: https://github.com/bytedance/deer-flow/pull/3883
[#3885]: https://github.com/bytedance/deer-flow/pull/3885
[#3886]: https://github.com/bytedance/deer-flow/pull/3886
[#3887]: https://github.com/bytedance/deer-flow/pull/3887
[#3889]: https://github.com/bytedance/deer-flow/pull/3889
[#3897]: https://github.com/bytedance/deer-flow/pull/3897
[#3900]: https://github.com/bytedance/deer-flow/pull/3900
[#3902]: https://github.com/bytedance/deer-flow/pull/3902
[#3904]: https://github.com/bytedance/deer-flow/pull/3904
[#3906]: https://github.com/bytedance/deer-flow/pull/3906
[#3907]: https://github.com/bytedance/deer-flow/pull/3907
[#3908]: https://github.com/bytedance/deer-flow/pull/3908
[#3912]: https://github.com/bytedance/deer-flow/pull/3912
[#3917]: https://github.com/bytedance/deer-flow/pull/3917
[#3920]: https://github.com/bytedance/deer-flow/pull/3920
[#3924]: https://github.com/bytedance/deer-flow/pull/3924
[#3926]: https://github.com/bytedance/deer-flow/pull/3926
[#3927]: https://github.com/bytedance/deer-flow/pull/3927
[#3928]: https://github.com/bytedance/deer-flow/pull/3928
[#3931]: https://github.com/bytedance/deer-flow/pull/3931
[#3934]: https://github.com/bytedance/deer-flow/pull/3934
[#3935]: https://github.com/bytedance/deer-flow/pull/3935
[#3938]: https://github.com/bytedance/deer-flow/pull/3938
[#3940]: https://github.com/bytedance/deer-flow/pull/3940
[#3941]: https://github.com/bytedance/deer-flow/pull/3941
[#3942]: https://github.com/bytedance/deer-flow/pull/3942
[#3944]: https://github.com/bytedance/deer-flow/pull/3944
[#3945]: https://github.com/bytedance/deer-flow/pull/3945
[#3949]: https://github.com/bytedance/deer-flow/pull/3949
[#3950]: https://github.com/bytedance/deer-flow/pull/3950
[#3951]: https://github.com/bytedance/deer-flow/pull/3951
[#3956]: https://github.com/bytedance/deer-flow/pull/3956
[#3959]: https://github.com/bytedance/deer-flow/pull/3959
[#3961]: https://github.com/bytedance/deer-flow/pull/3961
[#3964]: https://github.com/bytedance/deer-flow/pull/3964
[#3966]: https://github.com/bytedance/deer-flow/pull/3966
[#3967]: https://github.com/bytedance/deer-flow/pull/3967
[#3969]: https://github.com/bytedance/deer-flow/pull/3969
[#3971]: https://github.com/bytedance/deer-flow/pull/3971
[#3976]: https://github.com/bytedance/deer-flow/pull/3976
[#3980]: https://github.com/bytedance/deer-flow/pull/3980
[#3981]: https://github.com/bytedance/deer-flow/pull/3981
[#3982]: https://github.com/bytedance/deer-flow/pull/3982
[#3985]: https://github.com/bytedance/deer-flow/pull/3985
[#3986]: https://github.com/bytedance/deer-flow/pull/3986
[#3988]: https://github.com/bytedance/deer-flow/pull/3988
[#3989]: https://github.com/bytedance/deer-flow/pull/3989
[#3990]: https://github.com/bytedance/deer-flow/pull/3990
[#3991]: https://github.com/bytedance/deer-flow/pull/3991
[#3992]: https://github.com/bytedance/deer-flow/pull/3992
[#3993]: https://github.com/bytedance/deer-flow/pull/3993
[#3994]: https://github.com/bytedance/deer-flow/pull/3994
[#3996]: https://github.com/bytedance/deer-flow/pull/3996
[#4003]: https://github.com/bytedance/deer-flow/pull/4003
[#4004]: https://github.com/bytedance/deer-flow/pull/4004
[#4008]: https://github.com/bytedance/deer-flow/pull/4008
[#4009]: https://github.com/bytedance/deer-flow/pull/4009
[#4012]: https://github.com/bytedance/deer-flow/pull/4012
[#4016]: https://github.com/bytedance/deer-flow/pull/4016
[#4017]: https://github.com/bytedance/deer-flow/pull/4017
[#4018]: https://github.com/bytedance/deer-flow/pull/4018
[#4023]: https://github.com/bytedance/deer-flow/pull/4023
[#4024]: https://github.com/bytedance/deer-flow/pull/4024
[#4025]: https://github.com/bytedance/deer-flow/pull/4025
[#4026]: https://github.com/bytedance/deer-flow/pull/4026
[#4028]: https://github.com/bytedance/deer-flow/pull/4028
[#4033]: https://github.com/bytedance/deer-flow/pull/4033
[#4034]: https://github.com/bytedance/deer-flow/pull/4034
[#4035]: https://github.com/bytedance/deer-flow/pull/4035
[#4036]: https://github.com/bytedance/deer-flow/pull/4036
[#4038]: https://github.com/bytedance/deer-flow/pull/4038
[#4040]: https://github.com/bytedance/deer-flow/pull/4040
[#4051]: https://github.com/bytedance/deer-flow/pull/4051
[#4052]: https://github.com/bytedance/deer-flow/pull/4052
[#4053]: https://github.com/bytedance/deer-flow/pull/4053
[#4055]: https://github.com/bytedance/deer-flow/pull/4055
[#4058]: https://github.com/bytedance/deer-flow/pull/4058
[#4059]: https://github.com/bytedance/deer-flow/pull/4059
[#4060]: https://github.com/bytedance/deer-flow/pull/4060
[#4064]: https://github.com/bytedance/deer-flow/pull/4064
[#4065]: https://github.com/bytedance/deer-flow/pull/4065
[#4066]: https://github.com/bytedance/deer-flow/pull/4066
[#4067]: https://github.com/bytedance/deer-flow/pull/4067
[#4069]: https://github.com/bytedance/deer-flow/pull/4069
[#4072]: https://github.com/bytedance/deer-flow/pull/4072
[#4073]: https://github.com/bytedance/deer-flow/pull/4073
[#4074]: https://github.com/bytedance/deer-flow/pull/4074
[#4076]: https://github.com/bytedance/deer-flow/pull/4076
[#4077]: https://github.com/bytedance/deer-flow/pull/4077
[#4078]: https://github.com/bytedance/deer-flow/pull/4078
[#4079]: https://github.com/bytedance/deer-flow/pull/4079
[#4080]: https://github.com/bytedance/deer-flow/pull/4080
[#4081]: https://github.com/bytedance/deer-flow/pull/4081
[#4082]: https://github.com/bytedance/deer-flow/pull/4082
[#4084]: https://github.com/bytedance/deer-flow/pull/4084
[#4085]: https://github.com/bytedance/deer-flow/pull/4085
[#4090]: https://github.com/bytedance/deer-flow/pull/4090
[#4094]: https://github.com/bytedance/deer-flow/pull/4094
[#4095]: https://github.com/bytedance/deer-flow/pull/4095
[#4096]: https://github.com/bytedance/deer-flow/pull/4096
[#4097]: https://github.com/bytedance/deer-flow/pull/4097
[#4098]: https://github.com/bytedance/deer-flow/pull/4098
[#4099]: https://github.com/bytedance/deer-flow/pull/4099
[#4100]: https://github.com/bytedance/deer-flow/pull/4100
[#4101]: https://github.com/bytedance/deer-flow/pull/4101
[#4102]: https://github.com/bytedance/deer-flow/pull/4102
[#4103]: https://github.com/bytedance/deer-flow/pull/4103
[#4104]: https://github.com/bytedance/deer-flow/pull/4104
[#4105]: https://github.com/bytedance/deer-flow/pull/4105
[#4108]: https://github.com/bytedance/deer-flow/pull/4108
[#4114]: https://github.com/bytedance/deer-flow/pull/4114
[#4115]: https://github.com/bytedance/deer-flow/pull/4115
[#4117]: https://github.com/bytedance/deer-flow/pull/4117
[#4118]: https://github.com/bytedance/deer-flow/pull/4118
[#4119]: https://github.com/bytedance/deer-flow/pull/4119
[#4122]: https://github.com/bytedance/deer-flow/pull/4122
[#4124]: https://github.com/bytedance/deer-flow/pull/4124
[#4128]: https://github.com/bytedance/deer-flow/pull/4128
[#4129]: https://github.com/bytedance/deer-flow/pull/4129
[#4130]: https://github.com/bytedance/deer-flow/pull/4130
[#4131]: https://github.com/bytedance/deer-flow/pull/4131
[#4133]: https://github.com/bytedance/deer-flow/pull/4133
[#4136]: https://github.com/bytedance/deer-flow/pull/4136
[#4137]: https://github.com/bytedance/deer-flow/pull/4137
[#4140]: https://github.com/bytedance/deer-flow/pull/4140
[#4141]: https://github.com/bytedance/deer-flow/pull/4141
[#4143]: https://github.com/bytedance/deer-flow/pull/4143
[#4146]: https://github.com/bytedance/deer-flow/pull/4146
[#4147]: https://github.com/bytedance/deer-flow/pull/4147
[#4154]: https://github.com/bytedance/deer-flow/pull/4154
[#4155]: https://github.com/bytedance/deer-flow/pull/4155
[#4157]: https://github.com/bytedance/deer-flow/pull/4157
[#4160]: https://github.com/bytedance/deer-flow/pull/4160
[#4161]: https://github.com/bytedance/deer-flow/pull/4161
[#4162]: https://github.com/bytedance/deer-flow/pull/4162
[#4166]: https://github.com/bytedance/deer-flow/pull/4166
[#4169]: https://github.com/bytedance/deer-flow/pull/4169
[#4170]: https://github.com/bytedance/deer-flow/pull/4170
[#4171]: https://github.com/bytedance/deer-flow/pull/4171
[#4174]: https://github.com/bytedance/deer-flow/pull/4174
[#4178]: https://github.com/bytedance/deer-flow/pull/4178
[#4181]: https://github.com/bytedance/deer-flow/pull/4181
[#4187]: https://github.com/bytedance/deer-flow/pull/4187
[#4188]: https://github.com/bytedance/deer-flow/pull/4188
[#4190]: https://github.com/bytedance/deer-flow/pull/4190
[#4192]: https://github.com/bytedance/deer-flow/pull/4192
[#4193]: https://github.com/bytedance/deer-flow/pull/4193
[#4197]: https://github.com/bytedance/deer-flow/pull/4197
[#4199]: https://github.com/bytedance/deer-flow/pull/4199
[#4200]: https://github.com/bytedance/deer-flow/pull/4200
[#4202]: https://github.com/bytedance/deer-flow/pull/4202
[#4203]: https://github.com/bytedance/deer-flow/pull/4203
[#4208]: https://github.com/bytedance/deer-flow/pull/4208
[#4209]: https://github.com/bytedance/deer-flow/pull/4209
[#4210]: https://github.com/bytedance/deer-flow/pull/4210
[#4211]: https://github.com/bytedance/deer-flow/pull/4211
[#4215]: https://github.com/bytedance/deer-flow/pull/4215
[#4217]: https://github.com/bytedance/deer-flow/pull/4217
[#4218]: https://github.com/bytedance/deer-flow/pull/4218
[#4219]: https://github.com/bytedance/deer-flow/pull/4219
[#4222]: https://github.com/bytedance/deer-flow/pull/4222
[#4225]: https://github.com/bytedance/deer-flow/pull/4225
[#4229]: https://github.com/bytedance/deer-flow/pull/4229
[#4230]: https://github.com/bytedance/deer-flow/pull/4230
[#4231]: https://github.com/bytedance/deer-flow/pull/4231
[#4234]: https://github.com/bytedance/deer-flow/pull/4234
[#4235]: https://github.com/bytedance/deer-flow/pull/4235
[#4238]: https://github.com/bytedance/deer-flow/pull/4238
[#4239]: https://github.com/bytedance/deer-flow/pull/4239
[#4241]: https://github.com/bytedance/deer-flow/pull/4241
[#4242]: https://github.com/bytedance/deer-flow/pull/4242
[#4245]: https://github.com/bytedance/deer-flow/pull/4245
[#4246]: https://github.com/bytedance/deer-flow/pull/4246
[#4247]: https://github.com/bytedance/deer-flow/pull/4247
[#4250]: https://github.com/bytedance/deer-flow/pull/4250
[#4251]: https://github.com/bytedance/deer-flow/pull/4251
[#4253]: https://github.com/bytedance/deer-flow/pull/4253
[#4255]: https://github.com/bytedance/deer-flow/pull/4255
[#4256]: https://github.com/bytedance/deer-flow/pull/4256
[#4260]: https://github.com/bytedance/deer-flow/pull/4260
[#4262]: https://github.com/bytedance/deer-flow/pull/4262
[#4264]: https://github.com/bytedance/deer-flow/pull/4264
[#4266]: https://github.com/bytedance/deer-flow/pull/4266
[#4267]: https://github.com/bytedance/deer-flow/pull/4267
[#4268]: https://github.com/bytedance/deer-flow/pull/4268
[#4274]: https://github.com/bytedance/deer-flow/pull/4274
[#4275]: https://github.com/bytedance/deer-flow/pull/4275
[#4277]: https://github.com/bytedance/deer-flow/pull/4277
[#4278]: https://github.com/bytedance/deer-flow/pull/4278
[#4279]: https://github.com/bytedance/deer-flow/pull/4279
[#4283]: https://github.com/bytedance/deer-flow/pull/4283
[#4284]: https://github.com/bytedance/deer-flow/pull/4284
[#4287]: https://github.com/bytedance/deer-flow/pull/4287
[#4288]: https://github.com/bytedance/deer-flow/pull/4288
[#4292]: https://github.com/bytedance/deer-flow/pull/4292
[#4293]: https://github.com/bytedance/deer-flow/pull/4293
[#4298]: https://github.com/bytedance/deer-flow/pull/4298
[#4301]: https://github.com/bytedance/deer-flow/pull/4301
[#4302]: https://github.com/bytedance/deer-flow/pull/4302
[#4306]: https://github.com/bytedance/deer-flow/pull/4306
[#4309]: https://github.com/bytedance/deer-flow/pull/4309
[#4311]: https://github.com/bytedance/deer-flow/pull/4311
[#4314]: https://github.com/bytedance/deer-flow/pull/4314
[#4315]: https://github.com/bytedance/deer-flow/pull/4315
[#4316]: https://github.com/bytedance/deer-flow/pull/4316
[#4324]: https://github.com/bytedance/deer-flow/pull/4324
[#4326]: https://github.com/bytedance/deer-flow/pull/4326
[#4337]: https://github.com/bytedance/deer-flow/pull/4337
[#4347]: https://github.com/bytedance/deer-flow/pull/4347
[#4348]: https://github.com/bytedance/deer-flow/pull/4348
[#4354]: https://github.com/bytedance/deer-flow/pull/4354
[#4355]: https://github.com/bytedance/deer-flow/pull/4355
[#4356]: https://github.com/bytedance/deer-flow/pull/4356
[#4358]: https://github.com/bytedance/deer-flow/pull/4358
[#4360]: https://github.com/bytedance/deer-flow/pull/4360
[#4361]: https://github.com/bytedance/deer-flow/pull/4361
[#4364]: https://github.com/bytedance/deer-flow/pull/4364
[#4365]: https://github.com/bytedance/deer-flow/pull/4365
[#4370]: https://github.com/bytedance/deer-flow/pull/4370
[#4371]: https://github.com/bytedance/deer-flow/pull/4371
[#4373]: https://github.com/bytedance/deer-flow/pull/4373
[#4374]: https://github.com/bytedance/deer-flow/pull/4374
[#4376]: https://github.com/bytedance/deer-flow/pull/4376
[#4377]: https://github.com/bytedance/deer-flow/pull/4377
[#4381]: https://github.com/bytedance/deer-flow/pull/4381
[#4382]: https://github.com/bytedance/deer-flow/pull/4382
[#4383]: https://github.com/bytedance/deer-flow/pull/4383
[#4384]: https://github.com/bytedance/deer-flow/pull/4384
[#4385]: https://github.com/bytedance/deer-flow/pull/4385
[#4391]: https://github.com/bytedance/deer-flow/pull/4391
[#4392]: https://github.com/bytedance/deer-flow/pull/4392
[#4394]: https://github.com/bytedance/deer-flow/pull/4394
[#4395]: https://github.com/bytedance/deer-flow/pull/4395
[#4402]: https://github.com/bytedance/deer-flow/pull/4402
[#4403]: https://github.com/bytedance/deer-flow/pull/4403
[#4405]: https://github.com/bytedance/deer-flow/pull/4405
[#4406]: https://github.com/bytedance/deer-flow/pull/4406
[#4407]: https://github.com/bytedance/deer-flow/pull/4407
[#4408]: https://github.com/bytedance/deer-flow/pull/4408
[#4411]: https://github.com/bytedance/deer-flow/pull/4411
[#4414]: https://github.com/bytedance/deer-flow/pull/4414
[#4423]: https://github.com/bytedance/deer-flow/pull/4423
[#4424]: https://github.com/bytedance/deer-flow/pull/4424
[#4425]: https://github.com/bytedance/deer-flow/pull/4425
[#4426]: https://github.com/bytedance/deer-flow/pull/4426
[#4427]: https://github.com/bytedance/deer-flow/pull/4427
[#4429]: https://github.com/bytedance/deer-flow/pull/4429
[#4430]: https://github.com/bytedance/deer-flow/pull/4430
[#4431]: https://github.com/bytedance/deer-flow/pull/4431
[#4432]: https://github.com/bytedance/deer-flow/pull/4432
[#4434]: https://github.com/bytedance/deer-flow/pull/4434
[#4437]: https://github.com/bytedance/deer-flow/pull/4437
[#4439]: https://github.com/bytedance/deer-flow/pull/4439
[#4441]: https://github.com/bytedance/deer-flow/pull/4441
[#4442]: https://github.com/bytedance/deer-flow/pull/4442
[#4443]: https://github.com/bytedance/deer-flow/pull/4443
[#4444]: https://github.com/bytedance/deer-flow/pull/4444
[#4446]: https://github.com/bytedance/deer-flow/pull/4446
[#4447]: https://github.com/bytedance/deer-flow/pull/4447
[#4448]: https://github.com/bytedance/deer-flow/pull/4448
[#4450]: https://github.com/bytedance/deer-flow/pull/4450
[#4453]: https://github.com/bytedance/deer-flow/pull/4453
[#4456]: https://github.com/bytedance/deer-flow/pull/4456
[#4459]: https://github.com/bytedance/deer-flow/pull/4459
[#4460]: https://github.com/bytedance/deer-flow/pull/4460
[#4468]: https://github.com/bytedance/deer-flow/pull/4468
[#4469]: https://github.com/bytedance/deer-flow/pull/4469
[#4471]: https://github.com/bytedance/deer-flow/pull/4471
[#4472]: https://github.com/bytedance/deer-flow/pull/4472
[#4480]: https://github.com/bytedance/deer-flow/pull/4480
[#4482]: https://github.com/bytedance/deer-flow/pull/4482
[#4486]: https://github.com/bytedance/deer-flow/pull/4486
[#4489]: https://github.com/bytedance/deer-flow/pull/4489
[#4490]: https://github.com/bytedance/deer-flow/pull/4490
[#4493]: https://github.com/bytedance/deer-flow/pull/4493
[#4497]: https://github.com/bytedance/deer-flow/pull/4497
[#4500]: https://github.com/bytedance/deer-flow/pull/4500
[#4501]: https://github.com/bytedance/deer-flow/pull/4501
[#4504]: https://github.com/bytedance/deer-flow/pull/4504
[#4505]: https://github.com/bytedance/deer-flow/pull/4505
[#4506]: https://github.com/bytedance/deer-flow/pull/4506
[#4509]: https://github.com/bytedance/deer-flow/pull/4509
[#4510]: https://github.com/bytedance/deer-flow/pull/4510
[#4512]: https://github.com/bytedance/deer-flow/pull/4512
[#4513]: https://github.com/bytedance/deer-flow/pull/4513
[#4516]: https://github.com/bytedance/deer-flow/pull/4516
[#4518]: https://github.com/bytedance/deer-flow/pull/4518
[#4519]: https://github.com/bytedance/deer-flow/pull/4519
[#4524]: https://github.com/bytedance/deer-flow/pull/4524
[#4527]: https://github.com/bytedance/deer-flow/pull/4527
[#4528]: https://github.com/bytedance/deer-flow/pull/4528
[#4530]: https://github.com/bytedance/deer-flow/pull/4530
[#4533]: https://github.com/bytedance/deer-flow/pull/4533
[#4534]: https://github.com/bytedance/deer-flow/pull/4534
[#4535]: https://github.com/bytedance/deer-flow/pull/4535
[#4538]: https://github.com/bytedance/deer-flow/pull/4538
[#4539]: https://github.com/bytedance/deer-flow/pull/4539
[#4540]: https://github.com/bytedance/deer-flow/pull/4540
[#4541]: https://github.com/bytedance/deer-flow/pull/4541
[#4556]: https://github.com/bytedance/deer-flow/pull/4556
[#4558]: https://github.com/bytedance/deer-flow/pull/4558
[#4559]: https://github.com/bytedance/deer-flow/pull/4559
[#4564]: https://github.com/bytedance/deer-flow/pull/4564
[#4570]: https://github.com/bytedance/deer-flow/pull/4570
[#4574]: https://github.com/bytedance/deer-flow/pull/4574
[#4575]: https://github.com/bytedance/deer-flow/pull/4575
[#4577]: https://github.com/bytedance/deer-flow/pull/4577
[#4578]: https://github.com/bytedance/deer-flow/pull/4578
[#4582]: https://github.com/bytedance/deer-flow/pull/4582
[#4584]: https://github.com/bytedance/deer-flow/pull/4584
[#4587]: https://github.com/bytedance/deer-flow/pull/4587
[#4589]: https://github.com/bytedance/deer-flow/pull/4589
[#4590]: https://github.com/bytedance/deer-flow/pull/4590
[#4596]: https://github.com/bytedance/deer-flow/pull/4596
[#4599]: https://github.com/bytedance/deer-flow/pull/4599
[#4600]: https://github.com/bytedance/deer-flow/pull/4600
[#4604]: https://github.com/bytedance/deer-flow/pull/4604
[#4611]: https://github.com/bytedance/deer-flow/pull/4611
[#4615]: https://github.com/bytedance/deer-flow/pull/4615
[#4617]: https://github.com/bytedance/deer-flow/pull/4617
[#4618]: https://github.com/bytedance/deer-flow/pull/4618
[#4620]: https://github.com/bytedance/deer-flow/pull/4620
[#4623]: https://github.com/bytedance/deer-flow/pull/4623
[#4624]: https://github.com/bytedance/deer-flow/pull/4624
[#4625]: https://github.com/bytedance/deer-flow/pull/4625
[#4627]: https://github.com/bytedance/deer-flow/pull/4627
[#4629]: https://github.com/bytedance/deer-flow/pull/4629
[#4631]: https://github.com/bytedance/deer-flow/pull/4631
[#4633]: https://github.com/bytedance/deer-flow/pull/4633
[#4634]: https://github.com/bytedance/deer-flow/pull/4634
[#4635]: https://github.com/bytedance/deer-flow/pull/4635
[#4636]: https://github.com/bytedance/deer-flow/pull/4636
[#4638]: https://github.com/bytedance/deer-flow/pull/4638
[#4639]: https://github.com/bytedance/deer-flow/pull/4639
[#4643]: https://github.com/bytedance/deer-flow/pull/4643
[#4644]: https://github.com/bytedance/deer-flow/pull/4644
[#4647]: https://github.com/bytedance/deer-flow/pull/4647
[#4649]: https://github.com/bytedance/deer-flow/pull/4649
[#4657]: https://github.com/bytedance/deer-flow/pull/4657
[#4658]: https://github.com/bytedance/deer-flow/pull/4658
[#4659]: https://github.com/bytedance/deer-flow/pull/4659
[#4660]: https://github.com/bytedance/deer-flow/pull/4660
[#4665]: https://github.com/bytedance/deer-flow/pull/4665
[#4667]: https://github.com/bytedance/deer-flow/pull/4667
[#4668]: https://github.com/bytedance/deer-flow/pull/4668
[#4677]: https://github.com/bytedance/deer-flow/pull/4677
[#4681]: https://github.com/bytedance/deer-flow/pull/4681
[#4683]: https://github.com/bytedance/deer-flow/pull/4683
[#4684]: https://github.com/bytedance/deer-flow/pull/4684
[#4690]: https://github.com/bytedance/deer-flow/pull/4690
[#4693]: https://github.com/bytedance/deer-flow/pull/4693
[#4696]: https://github.com/bytedance/deer-flow/pull/4696
[#4701]: https://github.com/bytedance/deer-flow/pull/4701
[#4703]: https://github.com/bytedance/deer-flow/pull/4703
[#4707]: https://github.com/bytedance/deer-flow/pull/4707
[#4709]: https://github.com/bytedance/deer-flow/pull/4709
[#4713]: https://github.com/bytedance/deer-flow/pull/4713
[#4719]: https://github.com/bytedance/deer-flow/pull/4719
[#4722]: https://github.com/bytedance/deer-flow/pull/4722
[#4724]: https://github.com/bytedance/deer-flow/pull/4724
[#4725]: https://github.com/bytedance/deer-flow/pull/4725
[#4726]: https://github.com/bytedance/deer-flow/pull/4726
[#4727]: https://github.com/bytedance/deer-flow/pull/4727
[#4729]: https://github.com/bytedance/deer-flow/pull/4729
[#4730]: https://github.com/bytedance/deer-flow/pull/4730
[#4735]: https://github.com/bytedance/deer-flow/pull/4735
[#4736]: https://github.com/bytedance/deer-flow/pull/4736
[#4737]: https://github.com/bytedance/deer-flow/pull/4737
[#4738]: https://github.com/bytedance/deer-flow/pull/4738
[#4744]: https://github.com/bytedance/deer-flow/pull/4744
[#4745]: https://github.com/bytedance/deer-flow/pull/4745
[#4747]: https://github.com/bytedance/deer-flow/pull/4747
[#4748]: https://github.com/bytedance/deer-flow/pull/4748
[#4750]: https://github.com/bytedance/deer-flow/pull/4750
[#4752]: https://github.com/bytedance/deer-flow/pull/4752
[#4755]: https://github.com/bytedance/deer-flow/pull/4755
[#4758]: https://github.com/bytedance/deer-flow/pull/4758
[#4759]: https://github.com/bytedance/deer-flow/pull/4759
[#4760]: https://github.com/bytedance/deer-flow/pull/4760
[#4762]: https://github.com/bytedance/deer-flow/pull/4762
[#4764]: https://github.com/bytedance/deer-flow/pull/4764
[#4767]: https://github.com/bytedance/deer-flow/pull/4767
[#4769]: https://github.com/bytedance/deer-flow/pull/4769
[#4772]: https://github.com/bytedance/deer-flow/pull/4772
[#4780]: https://github.com/bytedance/deer-flow/pull/4780
[#4783]: https://github.com/bytedance/deer-flow/pull/4783
[#4785]: https://github.com/bytedance/deer-flow/pull/4785
[#4789]: https://github.com/bytedance/deer-flow/pull/4789
[#4792]: https://github.com/bytedance/deer-flow/pull/4792
[#4797]: https://github.com/bytedance/deer-flow/pull/4797
[#4800]: https://github.com/bytedance/deer-flow/pull/4800
[#4804]: https://github.com/bytedance/deer-flow/pull/4804
[#4806]: https://github.com/bytedance/deer-flow/pull/4806
[#4810]: https://github.com/bytedance/deer-flow/pull/4810
[#4812]: https://github.com/bytedance/deer-flow/pull/4812
[#4815]: https://github.com/bytedance/deer-flow/pull/4815
[#4816]: https://github.com/bytedance/deer-flow/pull/4816
[#4817]: https://github.com/bytedance/deer-flow/pull/4817
[#4820]: https://github.com/bytedance/deer-flow/pull/4820
[#4822]: https://github.com/bytedance/deer-flow/pull/4822
[#4823]: https://github.com/bytedance/deer-flow/commit/3a967d4f9abee1272c1b3f142310120367c38fb3
[#4825]: https://github.com/bytedance/deer-flow/commit/9668b35b1a66e22358b2447e3de256d9138ad5ad
[#4826]: https://github.com/bytedance/deer-flow/pull/4826
[#4827]: https://github.com/bytedance/deer-flow/pull/4827
[#4830]: https://github.com/bytedance/deer-flow/commit/adf6c422c2aa2aa023d6534369999981594f12e3
[#4833]: https://github.com/bytedance/deer-flow/pull/4833
[#4834]: https://github.com/bytedance/deer-flow/pull/4834
[#4836]: https://github.com/bytedance/deer-flow/pull/4836
[#4838]: https://github.com/bytedance/deer-flow/pull/4838
[#4839]: https://github.com/bytedance/deer-flow/pull/4839
[#4840]: https://github.com/bytedance/deer-flow/pull/4840
[#4842]: https://github.com/bytedance/deer-flow/pull/4842
[#4843]: https://github.com/bytedance/deer-flow/pull/4843
[#4844]: https://github.com/bytedance/deer-flow/pull/4844
[#4846]: https://github.com/bytedance/deer-flow/pull/4846
[#4848]: https://github.com/bytedance/deer-flow/pull/4848
[#4852]: https://github.com/bytedance/deer-flow/pull/4852
[#4853]: https://github.com/bytedance/deer-flow/pull/4853
[#4860]: https://github.com/bytedance/deer-flow/pull/4860
[#4861]: https://github.com/bytedance/deer-flow/pull/4861
[#4863]: https://github.com/bytedance/deer-flow/pull/4863
[#4865]: https://github.com/bytedance/deer-flow/pull/4865
[#4867]: https://github.com/bytedance/deer-flow/pull/4867
[#4868]: https://github.com/bytedance/deer-flow/pull/4868
[#4876]: https://github.com/bytedance/deer-flow/pull/4876
[#4877]: https://github.com/bytedance/deer-flow/pull/4877
[#4878]: https://github.com/bytedance/deer-flow/pull/4878
[#4882]: https://github.com/bytedance/deer-flow/pull/4882
[#4884]: https://github.com/bytedance/deer-flow/pull/4884
[#4887]: https://github.com/bytedance/deer-flow/pull/4887
[#4888]: https://github.com/bytedance/deer-flow/pull/4888
[#4892]: https://github.com/bytedance/deer-flow/pull/4892
[#4898]: https://github.com/bytedance/deer-flow/pull/4898
[#4901]: https://github.com/bytedance/deer-flow/pull/4901
[#4903]: https://github.com/bytedance/deer-flow/pull/4903
[#4911]: https://github.com/bytedance/deer-flow/pull/4911
[#4918]: https://github.com/bytedance/deer-flow/pull/4918
[#4919]: https://github.com/bytedance/deer-flow/pull/4919
[#4921]: https://github.com/bytedance/deer-flow/pull/4921
[#4928]: https://github.com/bytedance/deer-flow/commit/f1f4af99bbf1cffb83a80744bf6e4a44ee8f24be
[#4929]: https://github.com/bytedance/deer-flow/pull/4929
[#4933]: https://github.com/bytedance/deer-flow/pull/4933
[#4936]: https://github.com/bytedance/deer-flow/pull/4936
[#4938]: https://github.com/bytedance/deer-flow/pull/4938
[#4944]: https://github.com/bytedance/deer-flow/pull/4944
[#4946]: https://github.com/bytedance/deer-flow/pull/4946
[#4951]: https://github.com/bytedance/deer-flow/pull/4951
[#4952]: https://github.com/bytedance/deer-flow/pull/4952
[#4953]: https://github.com/bytedance/deer-flow/pull/4953
[#4955]: https://github.com/bytedance/deer-flow/pull/4955
[#4956]: https://github.com/bytedance/deer-flow/pull/4956
[#4959]: https://github.com/bytedance/deer-flow/pull/4959
[#4960]: https://github.com/bytedance/deer-flow/pull/4960
[#4962]: https://github.com/bytedance/deer-flow/pull/4962
[#4963]: https://github.com/bytedance/deer-flow/pull/4963
[#4965]: https://github.com/bytedance/deer-flow/pull/4965
[#4966]: https://github.com/bytedance/deer-flow/pull/4966
[#4970]: https://github.com/bytedance/deer-flow/pull/4970
[#4972]: https://github.com/bytedance/deer-flow/pull/4972
[#4977]: https://github.com/bytedance/deer-flow/pull/4977
[#4980]: https://github.com/bytedance/deer-flow/pull/4980
[#4983]: https://github.com/bytedance/deer-flow/pull/4983
[#4984]: https://github.com/bytedance/deer-flow/pull/4984
[#4986]: https://github.com/bytedance/deer-flow/pull/4986
[#4987]: https://github.com/bytedance/deer-flow/pull/4987
[#4989]: https://github.com/bytedance/deer-flow/pull/4989
[#4995]: https://github.com/bytedance/deer-flow/pull/4995
[#4998]: https://github.com/bytedance/deer-flow/pull/4998
[#5001]: https://github.com/bytedance/deer-flow/pull/5001
[#5003]: https://github.com/bytedance/deer-flow/pull/5003
[#5006]: https://github.com/bytedance/deer-flow/pull/5006
[#5008]: https://github.com/bytedance/deer-flow/pull/5008
[#5010]: https://github.com/bytedance/deer-flow/pull/5010
[#5014]: https://github.com/bytedance/deer-flow/pull/5014
[#5017]: https://github.com/bytedance/deer-flow/pull/5017
[#5018]: https://github.com/bytedance/deer-flow/pull/5018
[#5021]: https://github.com/bytedance/deer-flow/pull/5021
[#5022]: https://github.com/bytedance/deer-flow/pull/5022
[#5023]: https://github.com/bytedance/deer-flow/pull/5023
[#5025]: https://github.com/bytedance/deer-flow/pull/5025
[#5026]: https://github.com/bytedance/deer-flow/pull/5026
[#5027]: https://github.com/bytedance/deer-flow/pull/5027
[#5028]: https://github.com/bytedance/deer-flow/pull/5028
[#5030]: https://github.com/bytedance/deer-flow/pull/5030
[#5031]: https://github.com/bytedance/deer-flow/pull/5031
[#5036]: https://github.com/bytedance/deer-flow/pull/5036
[#5039]: https://github.com/bytedance/deer-flow/pull/5039
[#5041]: https://github.com/bytedance/deer-flow/pull/5041
[#5045]: https://github.com/bytedance/deer-flow/pull/5045
[#5047]: https://github.com/bytedance/deer-flow/commit/c6f6a01f56b04b6c99d73df82ed6053beb8c1a10
[#5049]: https://github.com/bytedance/deer-flow/pull/5049
[#5050]: https://github.com/bytedance/deer-flow/pull/5050
[#5051]: https://github.com/bytedance/deer-flow/pull/5051
[#5056]: https://github.com/bytedance/deer-flow/pull/5056
[#5057]: https://github.com/bytedance/deer-flow/pull/5057
[#5059]: https://github.com/bytedance/deer-flow/pull/5059
[#5062]: https://github.com/bytedance/deer-flow/pull/5062
[#5064]: https://github.com/bytedance/deer-flow/pull/5064
[#5066]: https://github.com/bytedance/deer-flow/pull/5066
[#5069]: https://github.com/bytedance/deer-flow/pull/5069
[#5071]: https://github.com/bytedance/deer-flow/pull/5071
[#5074]: https://github.com/bytedance/deer-flow/pull/5074
[#5076]: https://github.com/bytedance/deer-flow/pull/5076
[#5077]: https://github.com/bytedance/deer-flow/pull/5077
[#5080]: https://github.com/bytedance/deer-flow/pull/5080
[#5083]: https://github.com/bytedance/deer-flow/pull/5083
[#5086]: https://github.com/bytedance/deer-flow/pull/5086
[#5087]: https://github.com/bytedance/deer-flow/pull/5087
[#5089]: https://github.com/bytedance/deer-flow/pull/5089
[#5090]: https://github.com/bytedance/deer-flow/pull/5090
[#5092]: https://github.com/bytedance/deer-flow/pull/5092
[#5095]: https://github.com/bytedance/deer-flow/pull/5095
[#5099]: https://github.com/bytedance/deer-flow/pull/5099
[#5103]: https://github.com/bytedance/deer-flow/pull/5103
[#5104]: https://github.com/bytedance/deer-flow/pull/5104
[#5105]: https://github.com/bytedance/deer-flow/pull/5105
[#5109]: https://github.com/bytedance/deer-flow/pull/5109
[#5110]: https://github.com/bytedance/deer-flow/pull/5110
[#5111]: https://github.com/bytedance/deer-flow/pull/5111
[#5112]: https://github.com/bytedance/deer-flow/pull/5112
[#5117]: https://github.com/bytedance/deer-flow/pull/5117
[#5119]: https://github.com/bytedance/deer-flow/pull/5119
[#5123]: https://github.com/bytedance/deer-flow/pull/5123
[#5133]: https://github.com/bytedance/deer-flow/pull/5133
[#5134]: https://github.com/bytedance/deer-flow/pull/5134
[#5136]: https://github.com/bytedance/deer-flow/pull/5136
[#5137]: https://github.com/bytedance/deer-flow/pull/5137
[#5141]: https://github.com/bytedance/deer-flow/pull/5141
[#5145]: https://github.com/bytedance/deer-flow/pull/5145
[#5148]: https://github.com/bytedance/deer-flow/pull/5148
[#5149]: https://github.com/bytedance/deer-flow/pull/5149
[#5152]: https://github.com/bytedance/deer-flow/pull/5152
[#5153]: https://github.com/bytedance/deer-flow/pull/5153
[#5154]: https://github.com/bytedance/deer-flow/pull/5154
[#5155]: https://github.com/bytedance/deer-flow/pull/5155
[#5156]: https://github.com/bytedance/deer-flow/pull/5156
[#5159]: https://github.com/bytedance/deer-flow/pull/5159
[#5162]: https://github.com/bytedance/deer-flow/pull/5162
[#5163]: https://github.com/bytedance/deer-flow/pull/5163
[#5164]: https://github.com/bytedance/deer-flow/pull/5164
[#5166]: https://github.com/bytedance/deer-flow/pull/5166
[#5167]: https://github.com/bytedance/deer-flow/pull/5167
[#5168]: https://github.com/bytedance/deer-flow/pull/5168
[#5170]: https://github.com/bytedance/deer-flow/pull/5170
[#5178]: https://github.com/bytedance/deer-flow/pull/5178
[#5181]: https://github.com/bytedance/deer-flow/pull/5181
[#5183]: https://github.com/bytedance/deer-flow/pull/5183
[#5185]: https://github.com/bytedance/deer-flow/pull/5185
[#5187]: https://github.com/bytedance/deer-flow/pull/5187
[#5191]: https://github.com/bytedance/deer-flow/pull/5191
[#5197]: https://github.com/bytedance/deer-flow/pull/5197
[#5206]: https://github.com/bytedance/deer-flow/pull/5206
[#5209]: https://github.com/bytedance/deer-flow/pull/5209
[#5214]: https://github.com/bytedance/deer-flow/pull/5214
[#5216]: https://github.com/bytedance/deer-flow/pull/5216
[#5217]: https://github.com/bytedance/deer-flow/pull/5217
[#5219]: https://github.com/bytedance/deer-flow/pull/5219
[#5221]: https://github.com/bytedance/deer-flow/pull/5221
[#5224]: https://github.com/bytedance/deer-flow/commit/572744975d369fda88168aaa7b481282f939affe
[#5225]: https://github.com/bytedance/deer-flow/pull/5225
[#5227]: https://github.com/bytedance/deer-flow/pull/5227
[#5228]: https://github.com/bytedance/deer-flow/pull/5228
[#5232]: https://github.com/bytedance/deer-flow/pull/5232
[#5234]: https://github.com/bytedance/deer-flow/pull/5234
[#5236]: https://github.com/bytedance/deer-flow/pull/5236
[#5238]: https://github.com/bytedance/deer-flow/pull/5238
[#5239]: https://github.com/bytedance/deer-flow/pull/5239
[#5244]: https://github.com/bytedance/deer-flow/commit/9ce6fdcb2252ea005b4fa98ca50bd3857e1f681a
[#5245]: https://github.com/bytedance/deer-flow/pull/5245
[#5247]: https://github.com/bytedance/deer-flow/commit/fa89a125267be4213009376ec0e232a0c2411ca8
[#5249]: https://github.com/bytedance/deer-flow/pull/5249
[#5251]: https://github.com/bytedance/deer-flow/pull/5251
[#5254]: https://github.com/bytedance/deer-flow/pull/5254
[#5255]: https://github.com/bytedance/deer-flow/pull/5255
[#5261]: https://github.com/bytedance/deer-flow/pull/5261
[#5264]: https://github.com/bytedance/deer-flow/pull/5264
[#5265]: https://github.com/bytedance/deer-flow/pull/5265
[#5275]: https://github.com/bytedance/deer-flow/pull/5275
[#5278]: https://github.com/bytedance/deer-flow/pull/5278
[#5279]: https://github.com/bytedance/deer-flow/pull/5279
[#5280]: https://github.com/bytedance/deer-flow/pull/5280
[#5281]: https://github.com/bytedance/deer-flow/pull/5281
[#5282]: https://github.com/bytedance/deer-flow/pull/5282
[#5283]: https://github.com/bytedance/deer-flow/pull/5283
[#5284]: https://github.com/bytedance/deer-flow/pull/5284
[#5286]: https://github.com/bytedance/deer-flow/pull/5286
[#5287]: https://github.com/bytedance/deer-flow/pull/5287
[#5288]: https://github.com/bytedance/deer-flow/pull/5288
[#5289]: https://github.com/bytedance/deer-flow/pull/5289
[#5291]: https://github.com/bytedance/deer-flow/pull/5291
[#5293]: https://github.com/bytedance/deer-flow/pull/5293
[#5294]: https://github.com/bytedance/deer-flow/pull/5294
[#5296]: https://github.com/bytedance/deer-flow/pull/5296
[#5299]: https://github.com/bytedance/deer-flow/pull/5299
[#5304]: https://github.com/bytedance/deer-flow/pull/5304
[#5305]: https://github.com/bytedance/deer-flow/pull/5305
[#5306]: https://github.com/bytedance/deer-flow/pull/5306
[#5308]: https://github.com/bytedance/deer-flow/pull/5308
[#5309]: https://github.com/bytedance/deer-flow/pull/5309
[#5310]: https://github.com/bytedance/deer-flow/pull/5310
[#5312]: https://github.com/bytedance/deer-flow/pull/5312
[#5315]: https://github.com/bytedance/deer-flow/pull/5315
[#5316]: https://github.com/bytedance/deer-flow/pull/5316
[#5318]: https://github.com/bytedance/deer-flow/pull/5318
[#5321]: https://github.com/bytedance/deer-flow/pull/5321
[#5323]: https://github.com/bytedance/deer-flow/pull/5323
[#5324]: https://github.com/bytedance/deer-flow/pull/5324
[#5326]: https://github.com/bytedance/deer-flow/pull/5326
[#5329]: https://github.com/bytedance/deer-flow/pull/5329
[#5330]: https://github.com/bytedance/deer-flow/pull/5330
[#5332]: https://github.com/bytedance/deer-flow/pull/5332
[#5338]: https://github.com/bytedance/deer-flow/pull/5338
[#5341]: https://github.com/bytedance/deer-flow/pull/5341
[#5344]: https://github.com/bytedance/deer-flow/pull/5344
[#5347]: https://github.com/bytedance/deer-flow/pull/5347
[#5348]: https://github.com/bytedance/deer-flow/pull/5348
[#5350]: https://github.com/bytedance/deer-flow/pull/5350
[#5353]: https://github.com/bytedance/deer-flow/pull/5353
[#5355]: https://github.com/bytedance/deer-flow/pull/5355
[#5357]: https://github.com/bytedance/deer-flow/pull/5357
[#5359]: https://github.com/bytedance/deer-flow/pull/5359
[#5361]: https://github.com/bytedance/deer-flow/pull/5361
[#5363]: https://github.com/bytedance/deer-flow/pull/5363
[#5367]: https://github.com/bytedance/deer-flow/pull/5367
[#5369]: https://github.com/bytedance/deer-flow/pull/5369
[#5371]: https://github.com/bytedance/deer-flow/pull/5371
[#5373]: https://github.com/bytedance/deer-flow/commit/d5ae3882b6708fa9af7289a0c3c0be3eee157203
[#5374]: https://github.com/bytedance/deer-flow/pull/5374
[#5375]: https://github.com/bytedance/deer-flow/pull/5375
[#5377]: https://github.com/bytedance/deer-flow/pull/5377
[#5380]: https://github.com/bytedance/deer-flow/pull/5380
[#5381]: https://github.com/bytedance/deer-flow/pull/5381
[#5382]: https://github.com/bytedance/deer-flow/pull/5382
[#5384]: https://github.com/bytedance/deer-flow/pull/5384
[#5388]: https://github.com/bytedance/deer-flow/pull/5388
[#5389]: https://github.com/bytedance/deer-flow/pull/5389
[#5390]: https://github.com/bytedance/deer-flow/pull/5390
[#5392]: https://github.com/bytedance/deer-flow/pull/5392
[#5393]: https://github.com/bytedance/deer-flow/pull/5393
[#5395]: https://github.com/bytedance/deer-flow/pull/5395
[#5396]: https://github.com/bytedance/deer-flow/pull/5396
[#5397]: https://github.com/bytedance/deer-flow/pull/5397
[#5399]: https://github.com/bytedance/deer-flow/pull/5399
[#5401]: https://github.com/bytedance/deer-flow/pull/5401
[#5402]: https://github.com/bytedance/deer-flow/pull/5402
[#5403]: https://github.com/bytedance/deer-flow/pull/5403
[#5404]: https://github.com/bytedance/deer-flow/pull/5404
[#5405]: https://github.com/bytedance/deer-flow/pull/5405
[#5406]: https://github.com/bytedance/deer-flow/pull/5406
[#5407]: https://github.com/bytedance/deer-flow/pull/5407
[#5408]: https://github.com/bytedance/deer-flow/pull/5408
[#5410]: https://github.com/bytedance/deer-flow/pull/5410
[#5411]: https://github.com/bytedance/deer-flow/pull/5411
[#5413]: https://github.com/bytedance/deer-flow/commit/daf32cd24632f2cc7465aeb62f2a1e1e768eceb2
[#5415]: https://github.com/bytedance/deer-flow/pull/5415
[#5416]: https://github.com/bytedance/deer-flow/pull/5416
[#5418]: https://github.com/bytedance/deer-flow/pull/5418
[#5419]: https://github.com/bytedance/deer-flow/pull/5419
[#5421]: https://github.com/bytedance/deer-flow/pull/5421
[#5422]: https://github.com/bytedance/deer-flow/pull/5422
[#5424]: https://github.com/bytedance/deer-flow/pull/5424
[#5426]: https://github.com/bytedance/deer-flow/pull/5426
[#5427]: https://github.com/bytedance/deer-flow/pull/5427
[#5428]: https://github.com/bytedance/deer-flow/pull/5428
[#5429]: https://github.com/bytedance/deer-flow/pull/5429
[#5431]: https://github.com/bytedance/deer-flow/pull/5431
[#5432]: https://github.com/bytedance/deer-flow/pull/5432
[#5433]: https://github.com/bytedance/deer-flow/pull/5433
[#5436]: https://github.com/bytedance/deer-flow/pull/5436
[#5439]: https://github.com/bytedance/deer-flow/pull/5439
[#5440]: https://github.com/bytedance/deer-flow/pull/5440
[#5441]: https://github.com/bytedance/deer-flow/pull/5441
[#5442]: https://github.com/bytedance/deer-flow/pull/5442
[#5443]: https://github.com/bytedance/deer-flow/pull/5443
[#5444]: https://github.com/bytedance/deer-flow/pull/5444
[#5446]: https://github.com/bytedance/deer-flow/pull/5446
[#5447]: https://github.com/bytedance/deer-flow/pull/5447
[#5448]: https://github.com/bytedance/deer-flow/pull/5448
[#5449]: https://github.com/bytedance/deer-flow/pull/5449
[#5451]: https://github.com/bytedance/deer-flow/pull/5451
[#5453]: https://github.com/bytedance/deer-flow/pull/5453
[#5454]: https://github.com/bytedance/deer-flow/pull/5454
[#5455]: https://github.com/bytedance/deer-flow/pull/5455
[#5456]: https://github.com/bytedance/deer-flow/pull/5456
[#5458]: https://github.com/bytedance/deer-flow/pull/5458
[#5459]: https://github.com/bytedance/deer-flow/pull/5459
[#5461]: https://github.com/bytedance/deer-flow/pull/5461
[#5462]: https://github.com/bytedance/deer-flow/pull/5462
[#5463]: https://github.com/bytedance/deer-flow/pull/5463
[#5465]: https://github.com/bytedance/deer-flow/pull/5465
[#5467]: https://github.com/bytedance/deer-flow/pull/5467
[#5468]: https://github.com/bytedance/deer-flow/pull/5468
[#5469]: https://github.com/bytedance/deer-flow/pull/5469
[#5470]: https://github.com/bytedance/deer-flow/pull/5470
[#5474]: https://github.com/bytedance/deer-flow/pull/5474
[#5477]: https://github.com/bytedance/deer-flow/pull/5477
[#5478]: https://github.com/bytedance/deer-flow/pull/5478
[#5479]: https://github.com/bytedance/deer-flow/pull/5479
[#5480]: https://github.com/bytedance/deer-flow/pull/5480
[#5483]: https://github.com/bytedance/deer-flow/pull/5483
[#5484]: https://github.com/bytedance/deer-flow/pull/5484
[#5485]: https://github.com/bytedance/deer-flow/pull/5485
[#5486]: https://github.com/bytedance/deer-flow/pull/5486
[#5487]: https://github.com/bytedance/deer-flow/pull/5487
[#5488]: https://github.com/bytedance/deer-flow/pull/5488
[#5489]: https://github.com/bytedance/deer-flow/pull/5489
[#5490]: https://github.com/bytedance/deer-flow/pull/5490
[#5492]: https://github.com/bytedance/deer-flow/pull/5492
[#5494]: https://github.com/bytedance/deer-flow/pull/5494
[#5496]: https://github.com/bytedance/deer-flow/pull/5496
[#5497]: https://github.com/bytedance/deer-flow/pull/5497
[#5498]: https://github.com/bytedance/deer-flow/pull/5498
[#5501]: https://github.com/bytedance/deer-flow/pull/5501
[#5504]: https://github.com/bytedance/deer-flow/pull/5504
[#5505]: https://github.com/bytedance/deer-flow/pull/5505
[#5506]: https://github.com/bytedance/deer-flow/pull/5506
[#5507]: https://github.com/bytedance/deer-flow/pull/5507
[#5508]: https://github.com/bytedance/deer-flow/pull/5508
[#5509]: https://github.com/bytedance/deer-flow/pull/5509
[#5511]: https://github.com/bytedance/deer-flow/pull/5511
[#5515]: https://github.com/bytedance/deer-flow/pull/5515
[#5517]: https://github.com/bytedance/deer-flow/pull/5517
[#5518]: https://github.com/bytedance/deer-flow/pull/5518
[#5522]: https://github.com/bytedance/deer-flow/pull/5522
[#5524]: https://github.com/bytedance/deer-flow/pull/5524
[#5525]: https://github.com/bytedance/deer-flow/pull/5525
[#5526]: https://github.com/bytedance/deer-flow/pull/5526
[#5527]: https://github.com/bytedance/deer-flow/pull/5527
[#5528]: https://github.com/bytedance/deer-flow/pull/5528
[#5531]: https://github.com/bytedance/deer-flow/pull/5531
[#5534]: https://github.com/bytedance/deer-flow/pull/5534
[#5535]: https://github.com/bytedance/deer-flow/pull/5535
[#5536]: https://github.com/bytedance/deer-flow/pull/5536
[#5537]: https://github.com/bytedance/deer-flow/pull/5537
[#5538]: https://github.com/bytedance/deer-flow/pull/5538
[#5540]: https://github.com/bytedance/deer-flow/pull/5540
[#5541]: https://github.com/bytedance/deer-flow/pull/5541
[#5544]: https://github.com/bytedance/deer-flow/pull/5544
[#5545]: https://github.com/bytedance/deer-flow/pull/5545
[#5546]: https://github.com/bytedance/deer-flow/pull/5546
[#5547]: https://github.com/bytedance/deer-flow/pull/5547
[#5549]: https://github.com/bytedance/deer-flow/pull/5549
[#5551]: https://github.com/bytedance/deer-flow/pull/5551
[#5555]: https://github.com/bytedance/deer-flow/pull/5555
[#5556]: https://github.com/bytedance/deer-flow/pull/5556
[#5559]: https://github.com/bytedance/deer-flow/pull/5559
[#5560]: https://github.com/bytedance/deer-flow/pull/5560
[#5562]: https://github.com/bytedance/deer-flow/pull/5562
[#5563]: https://github.com/bytedance/deer-flow/pull/5563
[#5564]: https://github.com/bytedance/deer-flow/pull/5564
[#5565]: https://github.com/bytedance/deer-flow/pull/5565
[#5566]: https://github.com/bytedance/deer-flow/pull/5566
[#5567]: https://github.com/bytedance/deer-flow/pull/5567
[#5569]: https://github.com/bytedance/deer-flow/pull/5569
[#5570]: https://github.com/bytedance/deer-flow/pull/5570
[#5572]: https://github.com/bytedance/deer-flow/pull/5572
[#5573]: https://github.com/bytedance/deer-flow/pull/5573
[#5576]: https://github.com/bytedance/deer-flow/pull/5576
[#5577]: https://github.com/bytedance/deer-flow/pull/5577
[#5578]: https://github.com/bytedance/deer-flow/pull/5578
[#5579]: https://github.com/bytedance/deer-flow/pull/5579
[#5580]: https://github.com/bytedance/deer-flow/pull/5580
[#5581]: https://github.com/bytedance/deer-flow/pull/5581
[#5582]: https://github.com/bytedance/deer-flow/pull/5582
[#5583]: https://github.com/bytedance/deer-flow/pull/5583
[#5584]: https://github.com/bytedance/deer-flow/pull/5584
[#5586]: https://github.com/bytedance/deer-flow/pull/5586
[#5588]: https://github.com/bytedance/deer-flow/pull/5588
[#5591]: https://github.com/bytedance/deer-flow/pull/5591
[#5593]: https://github.com/bytedance/deer-flow/pull/5593
[#5594]: https://github.com/bytedance/deer-flow/pull/5594
[#5596]: https://github.com/bytedance/deer-flow/pull/5596
[#5601]: https://github.com/bytedance/deer-flow/pull/5601
[#5602]: https://github.com/bytedance/deer-flow/pull/5602
[#5605]: https://github.com/bytedance/deer-flow/pull/5605
[#5607]: https://github.com/bytedance/deer-flow/pull/5607
[#5609]: https://github.com/bytedance/deer-flow/pull/5609
[#5611]: https://github.com/bytedance/deer-flow/pull/5611
[#5612]: https://github.com/bytedance/deer-flow/pull/5612
[#5614]: https://github.com/bytedance/deer-flow/pull/5614
[#5616]: https://github.com/bytedance/deer-flow/pull/5616
[#5617]: https://github.com/bytedance/deer-flow/pull/5617
[#5621]: https://github.com/bytedance/deer-flow/pull/5621
[#5622]: https://github.com/bytedance/deer-flow/pull/5622
[#5623]: https://github.com/bytedance/deer-flow/pull/5623
[#5625]: https://github.com/bytedance/deer-flow/pull/5625
[#5630]: https://github.com/bytedance/deer-flow/pull/5630
[#5631]: https://github.com/bytedance/deer-flow/pull/5631
[#5634]: https://github.com/bytedance/deer-flow/pull/5634
[#5640]: https://github.com/bytedance/deer-flow/pull/5640
[#5643]: https://github.com/bytedance/deer-flow/pull/5643
[#5645]: https://github.com/bytedance/deer-flow/pull/5645
[#5647]: https://github.com/bytedance/deer-flow/pull/5647
[#5648]: https://github.com/bytedance/deer-flow/pull/5648
[#5649]: https://github.com/bytedance/deer-flow/pull/5649
[#5650]: https://github.com/bytedance/deer-flow/pull/5650
[#5651]: https://github.com/bytedance/deer-flow/pull/5651
[#5652]: https://github.com/bytedance/deer-flow/pull/5652
[#5654]: https://github.com/bytedance/deer-flow/pull/5654
[#5655]: https://github.com/bytedance/deer-flow/pull/5655
[#5656]: https://github.com/bytedance/deer-flow/pull/5656
[#5659]: https://github.com/bytedance/deer-flow/pull/5659
[#5662]: https://github.com/bytedance/deer-flow/pull/5662
[#5663]: https://github.com/bytedance/deer-flow/pull/5663
[#5664]: https://github.com/bytedance/deer-flow/pull/5664
[#5667]: https://github.com/bytedance/deer-flow/pull/5667
[#5669]: https://github.com/bytedance/deer-flow/pull/5669
[#5673]: https://github.com/bytedance/deer-flow/pull/5673
[#5676]: https://github.com/bytedance/deer-flow/pull/5676
[#5677]: https://github.com/bytedance/deer-flow/pull/5677
[#5678]: https://github.com/bytedance/deer-flow/pull/5678
[#5680]: https://github.com/bytedance/deer-flow/pull/5680
[#5682]: https://github.com/bytedance/deer-flow/pull/5682
[#5683]: https://github.com/bytedance/deer-flow/pull/5683
[#5684]: https://github.com/bytedance/deer-flow/pull/5684
[#5685]: https://github.com/bytedance/deer-flow/pull/5685
[#5687]: https://github.com/bytedance/deer-flow/pull/5687
[#5688]: https://github.com/bytedance/deer-flow/pull/5688
[#5691]: https://github.com/bytedance/deer-flow/pull/5691
[#5702]: https://github.com/bytedance/deer-flow/pull/5702
[#5703]: https://github.com/bytedance/deer-flow/pull/5703
[#5705]: https://github.com/bytedance/deer-flow/pull/5705
[#5711]: https://github.com/bytedance/deer-flow/pull/5711
[#5712]: https://github.com/bytedance/deer-flow/pull/5712
[#5718]: https://github.com/bytedance/deer-flow/pull/5718
[#5719]: https://github.com/bytedance/deer-flow/pull/5719
[#5723]: https://github.com/bytedance/deer-flow/pull/5723
[#5727]: https://github.com/bytedance/deer-flow/pull/5727
[#5729]: https://github.com/bytedance/deer-flow/pull/5729
[#5731]: https://github.com/bytedance/deer-flow/pull/5731
[#5733]: https://github.com/bytedance/deer-flow/pull/5733
[#5734]: https://github.com/bytedance/deer-flow/pull/5734
[#5735]: https://github.com/bytedance/deer-flow/pull/5735
[#5736]: https://github.com/bytedance/deer-flow/pull/5736
[#5738]: https://github.com/bytedance/deer-flow/pull/5738
[#5739]: https://github.com/bytedance/deer-flow/pull/5739
[#5740]: https://github.com/bytedance/deer-flow/commit/e7128dc7d6b4d49153b10f7276f010384ec4e6af
[#5741]: https://github.com/bytedance/deer-flow/commit/363b0fc1b4a5bd6c142d1f1df9fb9743cca550a3
[#5745]: https://github.com/bytedance/deer-flow/pull/5745
[#5748]: https://github.com/bytedance/deer-flow/pull/5748
[#5750]: https://github.com/bytedance/deer-flow/pull/5750
[#5752]: https://github.com/bytedance/deer-flow/pull/5752
[#5755]: https://github.com/bytedance/deer-flow/pull/5755
[#5756]: https://github.com/bytedance/deer-flow/pull/5756
[#5757]: https://github.com/bytedance/deer-flow/pull/5757
[#5758]: https://github.com/bytedance/deer-flow/pull/5758
[#5759]: https://github.com/bytedance/deer-flow/pull/5759
[#5760]: https://github.com/bytedance/deer-flow/pull/5760
[#5761]: https://github.com/bytedance/deer-flow/pull/5761
[#5762]: https://github.com/bytedance/deer-flow/pull/5762
[#5763]: https://github.com/bytedance/deer-flow/commit/39351315bf5d096fc84ad8307d3702b6aa5b3e24
[#5767]: https://github.com/bytedance/deer-flow/pull/5767
[#5769]: https://github.com/bytedance/deer-flow/pull/5769
[#5775]: https://github.com/bytedance/deer-flow/pull/5775
[#5776]: https://github.com/bytedance/deer-flow/pull/5776
[#5777]: https://github.com/bytedance/deer-flow/pull/5777
[#5778]: https://github.com/bytedance/deer-flow/pull/5778
[#5780]: https://github.com/bytedance/deer-flow/pull/5780
[#5782]: https://github.com/bytedance/deer-flow/pull/5782
[#5784]: https://github.com/bytedance/deer-flow/pull/5784
[#5785]: https://github.com/bytedance/deer-flow/pull/5785
[#5786]: https://github.com/bytedance/deer-flow/pull/5786
[#5788]: https://github.com/bytedance/deer-flow/pull/5788
[#5792]: https://github.com/bytedance/deer-flow/pull/5792
[#5794]: https://github.com/bytedance/deer-flow/pull/5794
[#5795]: https://github.com/bytedance/deer-flow/pull/5795
[#5796]: https://github.com/bytedance/deer-flow/pull/5796
[#5797]: https://github.com/bytedance/deer-flow/pull/5797
[#5798]: https://github.com/bytedance/deer-flow/pull/5798
[#5799]: https://github.com/bytedance/deer-flow/pull/5799
[#5801]: https://github.com/bytedance/deer-flow/pull/5801
[#5803]: https://github.com/bytedance/deer-flow/pull/5803
[#5804]: https://github.com/bytedance/deer-flow/pull/5804
[#5806]: https://github.com/bytedance/deer-flow/pull/5806
[#5807]: https://github.com/bytedance/deer-flow/pull/5807
[#5808]: https://github.com/bytedance/deer-flow/pull/5808
[#5811]: https://github.com/bytedance/deer-flow/pull/5811
[#5812]: https://github.com/bytedance/deer-flow/pull/5812
[#5815]: https://github.com/bytedance/deer-flow/pull/5815
[#5816]: https://github.com/bytedance/deer-flow/pull/5816
[#5819]: https://github.com/bytedance/deer-flow/pull/5819
[#5820]: https://github.com/bytedance/deer-flow/pull/5820
[#5823]: https://github.com/bytedance/deer-flow/pull/5823
[#5824]: https://github.com/bytedance/deer-flow/pull/5824
[#5826]: https://github.com/bytedance/deer-flow/pull/5826
[#5830]: https://github.com/bytedance/deer-flow/pull/5830
[#5833]: https://github.com/bytedance/deer-flow/pull/5833
[#5835]: https://github.com/bytedance/deer-flow/pull/5835
[#5836]: https://github.com/bytedance/deer-flow/pull/5836
[#5838]: https://github.com/bytedance/deer-flow/pull/5838
[#5839]: https://github.com/bytedance/deer-flow/pull/5839
[#5840]: https://github.com/bytedance/deer-flow/pull/5840
[#5841]: https://github.com/bytedance/deer-flow/pull/5841
[#5842]: https://github.com/bytedance/deer-flow/pull/5842
[#5843]: https://github.com/bytedance/deer-flow/pull/5843
[#5844]: https://github.com/bytedance/deer-flow/pull/5844
[#5845]: https://github.com/bytedance/deer-flow/pull/5845
[#5848]: https://github.com/bytedance/deer-flow/pull/5848
[#5849]: https://github.com/bytedance/deer-flow/pull/5849
[#5850]: https://github.com/bytedance/deer-flow/pull/5850
[#5852]: https://github.com/bytedance/deer-flow/pull/5852
[#5854]: https://github.com/bytedance/deer-flow/pull/5854
[#5855]: https://github.com/bytedance/deer-flow/pull/5855
[#5856]: https://github.com/bytedance/deer-flow/pull/5856
[#5857]: https://github.com/bytedance/deer-flow/pull/5857
[#5858]: https://github.com/bytedance/deer-flow/pull/5858
[#5859]: https://github.com/bytedance/deer-flow/pull/5859
[#5860]: https://github.com/bytedance/deer-flow/pull/5860
[#5861]: https://github.com/bytedance/deer-flow/pull/5861
[#5864]: https://github.com/bytedance/deer-flow/pull/5864
[#5870]: https://github.com/bytedance/deer-flow/pull/5870
[#5872]: https://github.com/bytedance/deer-flow/pull/5872
[#5875]: https://github.com/bytedance/deer-flow/pull/5875
[#5876]: https://github.com/bytedance/deer-flow/pull/5876
[#5879]: https://github.com/bytedance/deer-flow/pull/5879
[#5880]: https://github.com/bytedance/deer-flow/pull/5880
[#5881]: https://github.com/bytedance/deer-flow/pull/5881
[#5883]: https://github.com/bytedance/deer-flow/pull/5883
[#5884]: https://github.com/bytedance/deer-flow/commit/e8cb5e9c4f5f274401eeb555aff62e713035cbf4
[#5888]: https://github.com/bytedance/deer-flow/pull/5888
[#5890]: https://github.com/bytedance/deer-flow/pull/5890
[#5892]: https://github.com/bytedance/deer-flow/pull/5892
[#5893]: https://github.com/bytedance/deer-flow/pull/5893
[#5894]: https://github.com/bytedance/deer-flow/pull/5894
[#5897]: https://github.com/bytedance/deer-flow/pull/5897
[#5898]: https://github.com/bytedance/deer-flow/pull/5898
[#5899]: https://github.com/bytedance/deer-flow/pull/5899
[#5900]: https://github.com/bytedance/deer-flow/pull/5900
[#5902]: https://github.com/bytedance/deer-flow/pull/5902
[#5903]: https://github.com/bytedance/deer-flow/pull/5903
[#5905]: https://github.com/bytedance/deer-flow/pull/5905
[#5906]: https://github.com/bytedance/deer-flow/pull/5906
[#5908]: https://github.com/bytedance/deer-flow/pull/5908
[#5910]: https://github.com/bytedance/deer-flow/pull/5910
[#5911]: https://github.com/bytedance/deer-flow/pull/5911
[#5915]: https://github.com/bytedance/deer-flow/pull/5915
[#5917]: https://github.com/bytedance/deer-flow/pull/5917
[#5919]: https://github.com/bytedance/deer-flow/pull/5919
[#5921]: https://github.com/bytedance/deer-flow/pull/5921
[#5927]: https://github.com/bytedance/deer-flow/pull/5927
[#5928]: https://github.com/bytedance/deer-flow/pull/5928
[#5929]: https://github.com/bytedance/deer-flow/pull/5929
[#5931]: https://github.com/bytedance/deer-flow/pull/5931
[#5934]: https://github.com/bytedance/deer-flow/pull/5934
[#5935]: https://github.com/bytedance/deer-flow/pull/5935
[#5937]: https://github.com/bytedance/deer-flow/pull/5937
[#5943]: https://github.com/bytedance/deer-flow/pull/5943
[#5944]: https://github.com/bytedance/deer-flow/pull/5944
[#5945]: https://github.com/bytedance/deer-flow/pull/5945
[#5947]: https://github.com/bytedance/deer-flow/pull/5947
[#5948]: https://github.com/bytedance/deer-flow/pull/5948
[#5949]: https://github.com/bytedance/deer-flow/pull/5949
[#5950]: https://github.com/bytedance/deer-flow/pull/5950
[#5954]: https://github.com/bytedance/deer-flow/pull/5954
[#5956]: https://github.com/bytedance/deer-flow/pull/5956
[#5957]: https://github.com/bytedance/deer-flow/pull/5957
[#5959]: https://github.com/bytedance/deer-flow/pull/5959
[#5960]: https://github.com/bytedance/deer-flow/pull/5960
[#5961]: https://github.com/bytedance/deer-flow/pull/5961
[#5963]: https://github.com/bytedance/deer-flow/pull/5963
[#5964]: https://github.com/bytedance/deer-flow/pull/5964
[#5965]: https://github.com/bytedance/deer-flow/pull/5965
[#5966]: https://github.com/bytedance/deer-flow/pull/5966
[#5968]: https://github.com/bytedance/deer-flow/pull/5968
[#5973]: https://github.com/bytedance/deer-flow/issues/5973
[#5977]: https://github.com/bytedance/deer-flow/pull/5977
[#5978]: https://github.com/bytedance/deer-flow/pull/5978
[#5980]: https://github.com/bytedance/deer-flow/pull/5980
[#5981]: https://github.com/bytedance/deer-flow/pull/5981
[#5982]: https://github.com/bytedance/deer-flow/pull/5982
[#5983]: https://github.com/bytedance/deer-flow/pull/5983
[#5987]: https://github.com/bytedance/deer-flow/pull/5987
[#5988]: https://github.com/bytedance/deer-flow/pull/5988
[#5990]: https://github.com/bytedance/deer-flow/pull/5990
[#5991]: https://github.com/bytedance/deer-flow/pull/5991
[#5994]: https://github.com/bytedance/deer-flow/pull/5994
[#5998]: https://github.com/bytedance/deer-flow/pull/5998
[#5999]: https://github.com/bytedance/deer-flow/pull/5999
[#6000]: https://github.com/bytedance/deer-flow/pull/6000
[#6008]: https://github.com/bytedance/deer-flow/pull/6008
[#6009]: https://github.com/bytedance/deer-flow/commit/b87ebd940227465d611084e5bf49582aaeb4e9bd
[#6013]: https://github.com/bytedance/deer-flow/pull/6013
[#6015]: https://github.com/bytedance/deer-flow/commit/f87a04e581829ff35afd4fa228240071b486192f
[#6017]: https://github.com/bytedance/deer-flow/pull/6017
[#6018]: https://github.com/bytedance/deer-flow/pull/6018
[#6020]: https://github.com/bytedance/deer-flow/pull/6020
[#6023]: https://github.com/bytedance/deer-flow/pull/6023
[#6024]: https://github.com/bytedance/deer-flow/pull/6024
[#6026]: https://github.com/bytedance/deer-flow/pull/6026
[#6030]: https://github.com/bytedance/deer-flow/pull/6030
[#6034]: https://github.com/bytedance/deer-flow/pull/6034
[#6036]: https://github.com/bytedance/deer-flow/pull/6036
[#6040]: https://github.com/bytedance/deer-flow/pull/6040
[#6042]: https://github.com/bytedance/deer-flow/pull/6042
[#6045]: https://github.com/bytedance/deer-flow/pull/6045
[#6046]: https://github.com/bytedance/deer-flow/pull/6046
[#6048]: https://github.com/bytedance/deer-flow/pull/6048
[#6051]: https://github.com/bytedance/deer-flow/pull/6051
[#6054]: https://github.com/bytedance/deer-flow/pull/6054
[#6056]: https://github.com/bytedance/deer-flow/pull/6056
[#6057]: https://github.com/bytedance/deer-flow/pull/6057
[#6058]: https://github.com/bytedance/deer-flow/pull/6058
[#6059]: https://github.com/bytedance/deer-flow/pull/6059
[#6060]: https://github.com/bytedance/deer-flow/pull/6060
[#6062]: https://github.com/bytedance/deer-flow/pull/6062
[#6063]: https://github.com/bytedance/deer-flow/pull/6063
[#6066]: https://github.com/bytedance/deer-flow/commit/73fdbcfdf4b5f4037b62bc2ce9d8b60ec04e69f8
[#6067]: https://github.com/bytedance/deer-flow/pull/6067
[#6068]: https://github.com/bytedance/deer-flow/pull/6068
[#6069]: https://github.com/bytedance/deer-flow/pull/6069
[#6070]: https://github.com/bytedance/deer-flow/pull/6070
[#6071]: https://github.com/bytedance/deer-flow/pull/6071
[#6073]: https://github.com/bytedance/deer-flow/pull/6073
[#6074]: https://github.com/bytedance/deer-flow/pull/6074
[#6075]: https://github.com/bytedance/deer-flow/pull/6075
[#6076]: https://github.com/bytedance/deer-flow/pull/6076
[#6078]: https://github.com/bytedance/deer-flow/pull/6078
[#6081]: https://github.com/bytedance/deer-flow/pull/6081
[#6082]: https://github.com/bytedance/deer-flow/pull/6082
[#6083]: https://github.com/bytedance/deer-flow/pull/6083
[#6087]: https://github.com/bytedance/deer-flow/pull/6087
[#6088]: https://github.com/bytedance/deer-flow/pull/6088
[#6089]: https://github.com/bytedance/deer-flow/pull/6089
[#6091]: https://github.com/bytedance/deer-flow/pull/6091
[#6092]: https://github.com/bytedance/deer-flow/pull/6092
[#6093]: https://github.com/bytedance/deer-flow/pull/6093
[#6101]: https://github.com/bytedance/deer-flow/pull/6101
[#6102]: https://github.com/bytedance/deer-flow/pull/6102
[#6103]: https://github.com/bytedance/deer-flow/pull/6103
[#6105]: https://github.com/bytedance/deer-flow/pull/6105
[#6107]: https://github.com/bytedance/deer-flow/pull/6107
[#6109]: https://github.com/bytedance/deer-flow/pull/6109
[#6112]: https://github.com/bytedance/deer-flow/commit/52b21d13ac6e674a19cb76013d097e73f108c994
[#6113]: https://github.com/bytedance/deer-flow/pull/6113
[#6115]: https://github.com/bytedance/deer-flow/pull/6115
[#6117]: https://github.com/bytedance/deer-flow/pull/6117
[#6122]: https://github.com/bytedance/deer-flow/pull/6122
[#6126]: https://github.com/bytedance/deer-flow/pull/6126
[#6127]: https://github.com/bytedance/deer-flow/pull/6127
[#6128]: https://github.com/bytedance/deer-flow/pull/6128
[#6130]: https://github.com/bytedance/deer-flow/pull/6130
[#6132]: https://github.com/bytedance/deer-flow/pull/6132
[#6133]: https://github.com/bytedance/deer-flow/pull/6133
[#6134]: https://github.com/bytedance/deer-flow/pull/6134
[#6135]: https://github.com/bytedance/deer-flow/pull/6135
[#6136]: https://github.com/bytedance/deer-flow/pull/6136
[#6138]: https://github.com/bytedance/deer-flow/pull/6138
[#6140]: https://github.com/bytedance/deer-flow/pull/6140
[#6143]: https://github.com/bytedance/deer-flow/pull/6143
[#6148]: https://github.com/bytedance/deer-flow/pull/6148
[#6149]: https://github.com/bytedance/deer-flow/pull/6149
[#6150]: https://github.com/bytedance/deer-flow/pull/6150
[#6151]: https://github.com/bytedance/deer-flow/pull/6151
[#6152]: https://github.com/bytedance/deer-flow/pull/6152
[#6153]: https://github.com/bytedance/deer-flow/pull/6153
[#6154]: https://github.com/bytedance/deer-flow/pull/6154
[#6155]: https://github.com/bytedance/deer-flow/pull/6155
[#6158]: https://github.com/bytedance/deer-flow/pull/6158
[#6159]: https://github.com/bytedance/deer-flow/pull/6159
[#6160]: https://github.com/bytedance/deer-flow/pull/6160
[#6161]: https://github.com/bytedance/deer-flow/pull/6161
[#6162]: https://github.com/bytedance/deer-flow/pull/6162
[#6164]: https://github.com/bytedance/deer-flow/pull/6164
[#6165]: https://github.com/bytedance/deer-flow/pull/6165
[#6167]: https://github.com/bytedance/deer-flow/pull/6167
[#6168]: https://github.com/bytedance/deer-flow/pull/6168
[#6171]: https://github.com/bytedance/deer-flow/pull/6171
[#6172]: https://github.com/bytedance/deer-flow/pull/6172
[#6174]: https://github.com/bytedance/deer-flow/pull/6174
[#6175]: https://github.com/bytedance/deer-flow/pull/6175
[#6176]: https://github.com/bytedance/deer-flow/pull/6176
[#6178]: https://github.com/bytedance/deer-flow/pull/6178
[#6179]: https://github.com/bytedance/deer-flow/pull/6179
[#6180]: https://github.com/bytedance/deer-flow/pull/6180
[#6184]: https://github.com/bytedance/deer-flow/pull/6184
[#6185]: https://github.com/bytedance/deer-flow/pull/6185
[#6187]: https://github.com/bytedance/deer-flow/pull/6187
[#6188]: https://github.com/bytedance/deer-flow/pull/6188
[#6189]: https://github.com/bytedance/deer-flow/pull/6189
[#6190]: https://github.com/bytedance/deer-flow/pull/6190
[#6194]: https://github.com/bytedance/deer-flow/pull/6194
[#6195]: https://github.com/bytedance/deer-flow/pull/6195
[#6197]: https://github.com/bytedance/deer-flow/pull/6197
[#6198]: https://github.com/bytedance/deer-flow/pull/6198
[#6199]: https://github.com/bytedance/deer-flow/pull/6199
[#6201]: https://github.com/bytedance/deer-flow/pull/6201
[#6202]: https://github.com/bytedance/deer-flow/pull/6202
[#6206]: https://github.com/bytedance/deer-flow/pull/6206
[#6210]: https://github.com/bytedance/deer-flow/pull/6210
[#6211]: https://github.com/bytedance/deer-flow/pull/6211
[#6212]: https://github.com/bytedance/deer-flow/pull/6212
[#6214]: https://github.com/bytedance/deer-flow/pull/6214
[#6215]: https://github.com/bytedance/deer-flow/pull/6215
[#6217]: https://github.com/bytedance/deer-flow/pull/6217
[#6218]: https://github.com/bytedance/deer-flow/pull/6218
[#6219]: https://github.com/bytedance/deer-flow/pull/6219
[#6226]: https://github.com/bytedance/deer-flow/pull/6226
[#6227]: https://github.com/bytedance/deer-flow/pull/6227
[#6229]: https://github.com/bytedance/deer-flow/pull/6229
[#6230]: https://github.com/bytedance/deer-flow/pull/6230
[#6231]: https://github.com/bytedance/deer-flow/pull/6231
[#6232]: https://github.com/bytedance/deer-flow/pull/6232
[#6234]: https://github.com/bytedance/deer-flow/pull/6234
[#6236]: https://github.com/bytedance/deer-flow/pull/6236
[#6238]: https://github.com/bytedance/deer-flow/pull/6238
[#6243]: https://github.com/bytedance/deer-flow/pull/6243
[#6244]: https://github.com/bytedance/deer-flow/pull/6244
[#6247]: https://github.com/bytedance/deer-flow/pull/6247
[#6248]: https://github.com/bytedance/deer-flow/pull/6248
[#6249]: https://github.com/bytedance/deer-flow/pull/6249
[#6250]: https://github.com/bytedance/deer-flow/pull/6250
[#6252]: https://github.com/bytedance/deer-flow/pull/6252
[#6253]: https://github.com/bytedance/deer-flow/pull/6253
[#6255]: https://github.com/bytedance/deer-flow/pull/6255
[#6263]: https://github.com/bytedance/deer-flow/pull/6263
[#6266]: https://github.com/bytedance/deer-flow/pull/6266
[#6271]: https://github.com/bytedance/deer-flow/pull/6271
[#6272]: https://github.com/bytedance/deer-flow/pull/6272
[#6274]: https://github.com/bytedance/deer-flow/pull/6274
[#6276]: https://github.com/bytedance/deer-flow/pull/6276
[#6277]: https://github.com/bytedance/deer-flow/pull/6277
[#6279]: https://github.com/bytedance/deer-flow/pull/6279
[#6280]: https://github.com/bytedance/deer-flow/pull/6280
[#6281]: https://github.com/bytedance/deer-flow/pull/6281
[#6282]: https://github.com/bytedance/deer-flow/pull/6282
[#6283]: https://github.com/bytedance/deer-flow/pull/6283
[#6284]: https://github.com/bytedance/deer-flow/pull/6284
[#6287]: https://github.com/bytedance/deer-flow/pull/6287
[#6292]: https://github.com/bytedance/deer-flow/pull/6292
[#6297]: https://github.com/bytedance/deer-flow/pull/6297
[#6298]: https://github.com/bytedance/deer-flow/pull/6298
[#6299]: https://github.com/bytedance/deer-flow/pull/6299
[#6301]: https://github.com/bytedance/deer-flow/pull/6301
[#6302]: https://github.com/bytedance/deer-flow/pull/6302
[#6304]: https://github.com/bytedance/deer-flow/commit/b85e4ae74bb407e1e2396243a8a6e8f5b2420e3f
[#6305]: https://github.com/bytedance/deer-flow/pull/6305
[#6306]: https://github.com/bytedance/deer-flow/pull/6306
[#6307]: https://github.com/bytedance/deer-flow/pull/6307
[#6308]: https://github.com/bytedance/deer-flow/pull/6308
[#6309]: https://github.com/bytedance/deer-flow/pull/6309
[#6312]: https://github.com/bytedance/deer-flow/pull/6312
[#6313]: https://github.com/bytedance/deer-flow/pull/6313
[#6314]: https://github.com/bytedance/deer-flow/pull/6314
[#6315]: https://github.com/bytedance/deer-flow/pull/6315
[#6316]: https://github.com/bytedance/deer-flow/pull/6316
[#6317]: https://github.com/bytedance/deer-flow/pull/6317
[#6318]: https://github.com/bytedance/deer-flow/pull/6318
[#6319]: https://github.com/bytedance/deer-flow/pull/6319
[#6321]: https://github.com/bytedance/deer-flow/pull/6321
[#6323]: https://github.com/bytedance/deer-flow/pull/6323
[#6324]: https://github.com/bytedance/deer-flow/pull/6324
[#6326]: https://github.com/bytedance/deer-flow/pull/6326
[#6328]: https://github.com/bytedance/deer-flow/pull/6328
[#6329]: https://github.com/bytedance/deer-flow/pull/6329
[#6332]: https://github.com/bytedance/deer-flow/pull/6332
[#6333]: https://github.com/bytedance/deer-flow/pull/6333
[#6334]: https://github.com/bytedance/deer-flow/pull/6334
[#6335]: https://github.com/bytedance/deer-flow/pull/6335
[#6338]: https://github.com/bytedance/deer-flow/pull/6338
[#6339]: https://github.com/bytedance/deer-flow/pull/6339
[#6342]: https://github.com/bytedance/deer-flow/pull/6342
[#6343]: https://github.com/bytedance/deer-flow/pull/6343
[#6344]: https://github.com/bytedance/deer-flow/pull/6344
[#6347]: https://github.com/bytedance/deer-flow/pull/6347
[#6348]: https://github.com/bytedance/deer-flow/pull/6348
[#6349]: https://github.com/bytedance/deer-flow/pull/6349
[#6350]: https://github.com/bytedance/deer-flow/pull/6350
[#6351]: https://github.com/bytedance/deer-flow/pull/6351
[#6352]: https://github.com/bytedance/deer-flow/pull/6352
[#6354]: https://github.com/bytedance/deer-flow/pull/6354
[#6355]: https://github.com/bytedance/deer-flow/pull/6355
[#6356]: https://github.com/bytedance/deer-flow/pull/6356
[#6357]: https://github.com/bytedance/deer-flow/pull/6357
[#6359]: https://github.com/bytedance/deer-flow/pull/6359
[#6360]: https://github.com/bytedance/deer-flow/pull/6360
[#6361]: https://github.com/bytedance/deer-flow/pull/6361
[#6363]: https://github.com/bytedance/deer-flow/pull/6363
[#6365]: https://github.com/bytedance/deer-flow/pull/6365
[#6366]: https://github.com/bytedance/deer-flow/pull/6366
[#6369]: https://github.com/bytedance/deer-flow/pull/6369
[#6370]: https://github.com/bytedance/deer-flow/pull/6370
[#6372]: https://github.com/bytedance/deer-flow/pull/6372
[#6373]: https://github.com/bytedance/deer-flow/pull/6373
[#6378]: https://github.com/bytedance/deer-flow/pull/6378
[#6379]: https://github.com/bytedance/deer-flow/pull/6379
[#6382]: https://github.com/bytedance/deer-flow/pull/6382
[#6386]: https://github.com/bytedance/deer-flow/pull/6386
[#6387]: https://github.com/bytedance/deer-flow/pull/6387
[#6388]: https://github.com/bytedance/deer-flow/pull/6388
[#6389]: https://github.com/bytedance/deer-flow/pull/6389
[#6390]: https://github.com/bytedance/deer-flow/pull/6390
[#6391]: https://github.com/bytedance/deer-flow/pull/6391
[#6393]: https://github.com/bytedance/deer-flow/pull/6393
[#6394]: https://github.com/bytedance/deer-flow/pull/6394
[#6399]: https://github.com/bytedance/deer-flow/pull/6399
[#6400]: https://github.com/bytedance/deer-flow/pull/6400
[#6401]: https://github.com/bytedance/deer-flow/pull/6401
[#6402]: https://github.com/bytedance/deer-flow/pull/6402
[#6403]: https://github.com/bytedance/deer-flow/pull/6403
[#6404]: https://github.com/bytedance/deer-flow/pull/6404
[#6407]: https://github.com/bytedance/deer-flow/pull/6407
[#6408]: https://github.com/bytedance/deer-flow/pull/6408
[#6409]: https://github.com/bytedance/deer-flow/pull/6409
[#6412]: https://github.com/bytedance/deer-flow/pull/6412
[#6413]: https://github.com/bytedance/deer-flow/pull/6413
[#6416]: https://github.com/bytedance/deer-flow/pull/6416
[#6417]: https://github.com/bytedance/deer-flow/pull/6417
[#6419]: https://github.com/bytedance/deer-flow/pull/6419
[#6422]: https://github.com/bytedance/deer-flow/pull/6422
[#6423]: https://github.com/bytedance/deer-flow/pull/6423
[#6424]: https://github.com/bytedance/deer-flow/pull/6424
[#6425]: https://github.com/bytedance/deer-flow/pull/6425
[#6426]: https://github.com/bytedance/deer-flow/pull/6426
[#6427]: https://github.com/bytedance/deer-flow/pull/6427
[#6428]: https://github.com/bytedance/deer-flow/pull/6428
[#6430]: https://github.com/bytedance/deer-flow/pull/6430
[#6432]: https://github.com/bytedance/deer-flow/pull/6432
[#6433]: https://github.com/bytedance/deer-flow/pull/6433
[#6435]: https://github.com/bytedance/deer-flow/pull/6435
[#6436]: https://github.com/bytedance/deer-flow/pull/6436
[#6439]: https://github.com/bytedance/deer-flow/pull/6439
[#6441]: https://github.com/bytedance/deer-flow/pull/6441
[#6443]: https://github.com/bytedance/deer-flow/pull/6443
[#6445]: https://github.com/bytedance/deer-flow/pull/6445
[#6447]: https://github.com/bytedance/deer-flow/pull/6447
[#6448]: https://github.com/bytedance/deer-flow/pull/6448
[#6450]: https://github.com/bytedance/deer-flow/pull/6450
[#6455]: https://github.com/bytedance/deer-flow/pull/6455
[#6456]: https://github.com/bytedance/deer-flow/pull/6456
[#6458]: https://github.com/bytedance/deer-flow/pull/6458
[#6463]: https://github.com/bytedance/deer-flow/pull/6463
[#6465]: https://github.com/bytedance/deer-flow/pull/6465
[#6466]: https://github.com/bytedance/deer-flow/pull/6466
[#6467]: https://github.com/bytedance/deer-flow/pull/6467
[#6470]: https://github.com/bytedance/deer-flow/pull/6470
[#6473]: https://github.com/bytedance/deer-flow/pull/6473
[#6474]: https://github.com/bytedance/deer-flow/pull/6474
[#6476]: https://github.com/bytedance/deer-flow/pull/6476
[#6477]: https://github.com/bytedance/deer-flow/pull/6477
[#6478]: https://github.com/bytedance/deer-flow/pull/6478
[#6481]: https://github.com/bytedance/deer-flow/pull/6481
[#6483]: https://github.com/bytedance/deer-flow/pull/6483
[#6484]: https://github.com/bytedance/deer-flow/pull/6484
[#6485]: https://github.com/bytedance/deer-flow/pull/6485
[#6486]: https://github.com/bytedance/deer-flow/pull/6486
[#6487]: https://github.com/bytedance/deer-flow/pull/6487
[#6488]: https://github.com/bytedance/deer-flow/pull/6488
[#6489]: https://github.com/bytedance/deer-flow/pull/6489
[#6494]: https://github.com/bytedance/deer-flow/pull/6494
[#6495]: https://github.com/bytedance/deer-flow/pull/6495
[#6496]: https://github.com/bytedance/deer-flow/pull/6496
[#6497]: https://github.com/bytedance/deer-flow/pull/6497
[#6499]: https://github.com/bytedance/deer-flow/pull/6499
[#6501]: https://github.com/bytedance/deer-flow/pull/6501
[#6502]: https://github.com/bytedance/deer-flow/pull/6502
[#6503]: https://github.com/bytedance/deer-flow/pull/6503
[#6504]: https://github.com/bytedance/deer-flow/pull/6504
[#6505]: https://github.com/bytedance/deer-flow/pull/6505
[#6506]: https://github.com/bytedance/deer-flow/pull/6506
[#6508]: https://github.com/bytedance/deer-flow/pull/6508
[#6510]: https://github.com/bytedance/deer-flow/pull/6510
[#6511]: https://github.com/bytedance/deer-flow/pull/6511
[#6512]: https://github.com/bytedance/deer-flow/pull/6512
[#6513]: https://github.com/bytedance/deer-flow/pull/6513
[#6514]: https://github.com/bytedance/deer-flow/pull/6514
[#6515]: https://github.com/bytedance/deer-flow/pull/6515
[#6517]: https://github.com/bytedance/deer-flow/pull/6517
[#6519]: https://github.com/bytedance/deer-flow/pull/6519
[#6520]: https://github.com/bytedance/deer-flow/pull/6520
[#6521]: https://github.com/bytedance/deer-flow/pull/6521
[#6522]: https://github.com/bytedance/deer-flow/pull/6522
[#6523]: https://github.com/bytedance/deer-flow/pull/6523
[#6524]: https://github.com/bytedance/deer-flow/pull/6524
[#6527]: https://github.com/bytedance/deer-flow/pull/6527
[#6529]: https://github.com/bytedance/deer-flow/pull/6529
[#6530]: https://github.com/bytedance/deer-flow/pull/6530
[#6531]: https://github.com/bytedance/deer-flow/pull/6531
[#6533]: https://github.com/bytedance/deer-flow/pull/6533
[#6534]: https://github.com/bytedance/deer-flow/pull/6534
[#6535]: https://github.com/bytedance/deer-flow/pull/6535
[#6536]: https://github.com/bytedance/deer-flow/pull/6536
[#6537]: https://github.com/bytedance/deer-flow/pull/6537
[#6538]: https://github.com/bytedance/deer-flow/pull/6538
[#6543]: https://github.com/bytedance/deer-flow/pull/6543
[#6544]: https://github.com/bytedance/deer-flow/pull/6544
[#6545]: https://github.com/bytedance/deer-flow/pull/6545
[#6546]: https://github.com/bytedance/deer-flow/pull/6546
[#6547]: https://github.com/bytedance/deer-flow/pull/6547
[#6548]: https://github.com/bytedance/deer-flow/pull/6548
[#6550]: https://github.com/bytedance/deer-flow/pull/6550
[#6552]: https://github.com/bytedance/deer-flow/pull/6552
[#6556]: https://github.com/bytedance/deer-flow/pull/6556
[#6558]: https://github.com/bytedance/deer-flow/pull/6558
[#6565]: https://github.com/bytedance/deer-flow/pull/6565
[#6566]: https://github.com/bytedance/deer-flow/pull/6566
[#6571]: https://github.com/bytedance/deer-flow/pull/6571
[#6573]: https://github.com/bytedance/deer-flow/pull/6573
[#6574]: https://github.com/bytedance/deer-flow/pull/6574
[#6579]: https://github.com/bytedance/deer-flow/pull/6579
[#6580]: https://github.com/bytedance/deer-flow/pull/6580
[#6581]: https://github.com/bytedance/deer-flow/pull/6581
[#6582]: https://github.com/bytedance/deer-flow/pull/6582
[#6585]: https://github.com/bytedance/deer-flow/pull/6585
[#6587]: https://github.com/bytedance/deer-flow/pull/6587
[#6588]: https://github.com/bytedance/deer-flow/pull/6588
[#6590]: https://github.com/bytedance/deer-flow/pull/6590
[#6592]: https://github.com/bytedance/deer-flow/pull/6592
[#6595]: https://github.com/bytedance/deer-flow/pull/6595
[#6598]: https://github.com/bytedance/deer-flow/pull/6598
[#6603]: https://github.com/bytedance/deer-flow/pull/6603
[#6605]: https://github.com/bytedance/deer-flow/pull/6605
[#6606]: https://github.com/bytedance/deer-flow/pull/6606
[#6608]: https://github.com/bytedance/deer-flow/pull/6608
[#6611]: https://github.com/bytedance/deer-flow/pull/6611
[#6613]: https://github.com/bytedance/deer-flow/pull/6613
[#6614]: https://github.com/bytedance/deer-flow/pull/6614
[#6615]: https://github.com/bytedance/deer-flow/pull/6615
[#6617]: https://github.com/bytedance/deer-flow/pull/6617
[#6618]: https://github.com/bytedance/deer-flow/pull/6618
[#6619]: https://github.com/bytedance/deer-flow/pull/6619
[#6620]: https://github.com/bytedance/deer-flow/pull/6620
[#6623]: https://github.com/bytedance/deer-flow/pull/6623
[#6628]: https://github.com/bytedance/deer-flow/pull/6628
[#6630]: https://github.com/bytedance/deer-flow/pull/6630
[#6635]: https://github.com/bytedance/deer-flow/pull/6635
[#6636]: https://github.com/bytedance/deer-flow/pull/6636
[#6638]: https://github.com/bytedance/deer-flow/pull/6638
[#6639]: https://github.com/bytedance/deer-flow/pull/6639
[#6641]: https://github.com/bytedance/deer-flow/pull/6641
[#6645]: https://github.com/bytedance/deer-flow/pull/6645
[#6648]: https://github.com/bytedance/deer-flow/pull/6648
[#6656]: https://github.com/bytedance/deer-flow/pull/6656
[#6659]: https://github.com/bytedance/deer-flow/pull/6659
[#6661]: https://github.com/bytedance/deer-flow/pull/6661
[#6662]: https://github.com/bytedance/deer-flow/pull/6662
[#6664]: https://github.com/bytedance/deer-flow/pull/6664
[#6665]: https://github.com/bytedance/deer-flow/pull/6665
[#6666]: https://github.com/bytedance/deer-flow/pull/6666
[#6668]: https://github.com/bytedance/deer-flow/pull/6668
[#6669]: https://github.com/bytedance/deer-flow/pull/6669
[#6670]: https://github.com/bytedance/deer-flow/pull/6670
[#6671]: https://github.com/bytedance/deer-flow/pull/6671
[#6672]: https://github.com/bytedance/deer-flow/pull/6672
[#6673]: https://github.com/bytedance/deer-flow/pull/6673
[#6674]: https://github.com/bytedance/deer-flow/pull/6674
[#6676]: https://github.com/bytedance/deer-flow/pull/6676
[#6680]: https://github.com/bytedance/deer-flow/pull/6680
[#6681]: https://github.com/bytedance/deer-flow/pull/6681
[#6683]: https://github.com/bytedance/deer-flow/pull/6683
[#6685]: https://github.com/bytedance/deer-flow/pull/6685
[#6688]: https://github.com/bytedance/deer-flow/pull/6688
[#6689]: https://github.com/bytedance/deer-flow/pull/6689
[#6690]: https://github.com/bytedance/deer-flow/pull/6690
[#6691]: https://github.com/bytedance/deer-flow/pull/6691
[#6692]: https://github.com/bytedance/deer-flow/pull/6692
[#6693]: https://github.com/bytedance/deer-flow/pull/6693
[#6699]: https://github.com/bytedance/deer-flow/pull/6699
[#6700]: https://github.com/bytedance/deer-flow/pull/6700
[#6701]: https://github.com/bytedance/deer-flow/pull/6701
[#6702]: https://github.com/bytedance/deer-flow/pull/6702
[#6706]: https://github.com/bytedance/deer-flow/pull/6706
[#6709]: https://github.com/bytedance/deer-flow/pull/6709
[#6714]: https://github.com/bytedance/deer-flow/pull/6714
[#6715]: https://github.com/bytedance/deer-flow/pull/6715
[#6716]: https://github.com/bytedance/deer-flow/pull/6716
[#6717]: https://github.com/bytedance/deer-flow/pull/6717
[#6719]: https://github.com/bytedance/deer-flow/pull/6719
[#6727]: https://github.com/bytedance/deer-flow/pull/6727
[#6729]: https://github.com/bytedance/deer-flow/pull/6729
[#6730]: https://github.com/bytedance/deer-flow/pull/6730
[#6731]: https://github.com/bytedance/deer-flow/pull/6731
[#6732]: https://github.com/bytedance/deer-flow/pull/6732
[#6733]: https://github.com/bytedance/deer-flow/pull/6733
[#6734]: https://github.com/bytedance/deer-flow/pull/6734
[#6739]: https://github.com/bytedance/deer-flow/pull/6739
[#6740]: https://github.com/bytedance/deer-flow/pull/6740
[#6741]: https://github.com/bytedance/deer-flow/pull/6741
[#6742]: https://github.com/bytedance/deer-flow/pull/6742
[#6746]: https://github.com/bytedance/deer-flow/pull/6746
[#6747]: https://github.com/bytedance/deer-flow/pull/6747
[#6749]: https://github.com/bytedance/deer-flow/pull/6749
[#6753]: https://github.com/bytedance/deer-flow/pull/6753
[#6754]: https://github.com/bytedance/deer-flow/pull/6754
[#6755]: https://github.com/bytedance/deer-flow/pull/6755
[#6756]: https://github.com/bytedance/deer-flow/pull/6756
[#6757]: https://github.com/bytedance/deer-flow/pull/6757
[#6762]: https://github.com/bytedance/deer-flow/pull/6762
[#6764]: https://github.com/bytedance/deer-flow/pull/6764
[#6768]: https://github.com/bytedance/deer-flow/pull/6768
[#6770]: https://github.com/bytedance/deer-flow/pull/6770
[#6772]: https://github.com/bytedance/deer-flow/pull/6772
[#6774]: https://github.com/bytedance/deer-flow/pull/6774
[#6776]: https://github.com/bytedance/deer-flow/pull/6776
[#6779]: https://github.com/bytedance/deer-flow/pull/6779
[#6780]: https://github.com/bytedance/deer-flow/pull/6780
[#6781]: https://github.com/bytedance/deer-flow/pull/6781
[#6782]: https://github.com/bytedance/deer-flow/pull/6782
[#6783]: https://github.com/bytedance/deer-flow/pull/6783
[#6785]: https://github.com/bytedance/deer-flow/pull/6785
[#6787]: https://github.com/bytedance/deer-flow/pull/6787
[#6788]: https://github.com/bytedance/deer-flow/pull/6788
[#6791]: https://github.com/bytedance/deer-flow/pull/6791
[#6793]: https://github.com/bytedance/deer-flow/pull/6793
[#6794]: https://github.com/bytedance/deer-flow/pull/6794
[#6795]: https://github.com/bytedance/deer-flow/pull/6795
[#6796]: https://github.com/bytedance/deer-flow/pull/6796
[#6798]: https://github.com/bytedance/deer-flow/pull/6798
[#6799]: https://github.com/bytedance/deer-flow/pull/6799
[#6800]: https://github.com/bytedance/deer-flow/pull/6800
[#6803]: https://github.com/bytedance/deer-flow/pull/6803
[#6804]: https://github.com/bytedance/deer-flow/pull/6804
[#6806]: https://github.com/bytedance/deer-flow/pull/6806
[#6808]: https://github.com/bytedance/deer-flow/pull/6808
[#6810]: https://github.com/bytedance/deer-flow/pull/6810
[#6811]: https://github.com/bytedance/deer-flow/pull/6811
[#6812]: https://github.com/bytedance/deer-flow/pull/6812
[#6813]: https://github.com/bytedance/deer-flow/pull/6813
[#6817]: https://github.com/bytedance/deer-flow/pull/6817
[#6819]: https://github.com/bytedance/deer-flow/pull/6819
[#6821]: https://github.com/bytedance/deer-flow/pull/6821
[#6823]: https://github.com/bytedance/deer-flow/pull/6823
[#6824]: https://github.com/bytedance/deer-flow/pull/6824
[#6827]: https://github.com/bytedance/deer-flow/pull/6827
[#6828]: https://github.com/bytedance/deer-flow/pull/6828
[#6829]: https://github.com/bytedance/deer-flow/pull/6829
[#6831]: https://github.com/bytedance/deer-flow/pull/6831
[#6832]: https://github.com/bytedance/deer-flow/pull/6832
[#6834]: https://github.com/bytedance/deer-flow/pull/6834
[#6836]: https://github.com/bytedance/deer-flow/pull/6836
[#6838]: https://github.com/bytedance/deer-flow/pull/6838
[#6839]: https://github.com/bytedance/deer-flow/pull/6839
[#6843]: https://github.com/bytedance/deer-flow/pull/6843
[#6844]: https://github.com/bytedance/deer-flow/pull/6844
[#6845]: https://github.com/bytedance/deer-flow/pull/6845
[#6846]: https://github.com/bytedance/deer-flow/pull/6846
[#6848]: https://github.com/bytedance/deer-flow/pull/6848
[#6850]: https://github.com/bytedance/deer-flow/pull/6850
[#6852]: https://github.com/bytedance/deer-flow/pull/6852
[#6855]: https://github.com/bytedance/deer-flow/pull/6855
[#6857]: https://github.com/bytedance/deer-flow/pull/6857
[#6858]: https://github.com/bytedance/deer-flow/pull/6858
[#6859]: https://github.com/bytedance/deer-flow/pull/6859
[#6861]: https://github.com/bytedance/deer-flow/pull/6861
[#6863]: https://github.com/bytedance/deer-flow/pull/6863
[#6865]: https://github.com/bytedance/deer-flow/pull/6865
[#6868]: https://github.com/bytedance/deer-flow/pull/6868
[#6870]: https://github.com/bytedance/deer-flow/pull/6870
[#6871]: https://github.com/bytedance/deer-flow/pull/6871
[#6876]: https://github.com/bytedance/deer-flow/pull/6876
[#6878]: https://github.com/bytedance/deer-flow/pull/6878
[#6880]: https://github.com/bytedance/deer-flow/pull/6880
[#6882]: https://github.com/bytedance/deer-flow/pull/6882
[#6885]: https://github.com/bytedance/deer-flow/pull/6885
[#6886]: https://github.com/bytedance/deer-flow/pull/6886
[#6888]: https://github.com/bytedance/deer-flow/pull/6888
[#6891]: https://github.com/bytedance/deer-flow/pull/6891
[#6893]: https://github.com/bytedance/deer-flow/pull/6893
[#6894]: https://github.com/bytedance/deer-flow/pull/6894
[#6897]: https://github.com/bytedance/deer-flow/pull/6897
[#6898]: https://github.com/bytedance/deer-flow/pull/6898
[#6900]: https://github.com/bytedance/deer-flow/pull/6900
[#6901]: https://github.com/bytedance/deer-flow/pull/6901
[#6903]: https://github.com/bytedance/deer-flow/pull/6903
[#6904]: https://github.com/bytedance/deer-flow/pull/6904
[#6907]: https://github.com/bytedance/deer-flow/pull/6907
[#6909]: https://github.com/bytedance/deer-flow/pull/6909
[#6910]: https://github.com/bytedance/deer-flow/pull/6910
[#6913]: https://github.com/bytedance/deer-flow/pull/6913
[#6914]: https://github.com/bytedance/deer-flow/pull/6914
[#6916]: https://github.com/bytedance/deer-flow/pull/6916
[#6917]: https://github.com/bytedance/deer-flow/pull/6917
[#6918]: https://github.com/bytedance/deer-flow/pull/6918
[#6919]: https://github.com/bytedance/deer-flow/pull/6919
[#6920]: https://github.com/bytedance/deer-flow/pull/6920
[#6923]: https://github.com/bytedance/deer-flow/pull/6923
[#6924]: https://github.com/bytedance/deer-flow/pull/6924
[#6927]: https://github.com/bytedance/deer-flow/pull/6927
[#6929]: https://github.com/bytedance/deer-flow/pull/6929
[#6930]: https://github.com/bytedance/deer-flow/pull/6930
[#6931]: https://github.com/bytedance/deer-flow/pull/6931
[#6932]: https://github.com/bytedance/deer-flow/pull/6932
[#6934]: https://github.com/bytedance/deer-flow/pull/6934
[#6935]: https://github.com/bytedance/deer-flow/pull/6935
[#6938]: https://github.com/bytedance/deer-flow/pull/6938
[#6939]: https://github.com/bytedance/deer-flow/pull/6939
[#6945]: https://github.com/bytedance/deer-flow/pull/6945
[#6946]: https://github.com/bytedance/deer-flow/pull/6946
[#6948]: https://github.com/bytedance/deer-flow/pull/6948
[#6950]: https://github.com/bytedance/deer-flow/pull/6950
[#6951]: https://github.com/bytedance/deer-flow/pull/6951
[#6952]: https://github.com/bytedance/deer-flow/pull/6952
[#6953]: https://github.com/bytedance/deer-flow/pull/6953
[#6957]: https://github.com/bytedance/deer-flow/pull/6957
[#6959]: https://github.com/bytedance/deer-flow/pull/6959
[#6961]: https://github.com/bytedance/deer-flow/pull/6961
[#6965]: https://github.com/bytedance/deer-flow/pull/6965
[#6967]: https://github.com/bytedance/deer-flow/pull/6967
[#6969]: https://github.com/bytedance/deer-flow/pull/6969
[#6971]: https://github.com/bytedance/deer-flow/pull/6971
[#6973]: https://github.com/bytedance/deer-flow/pull/6973
[#6975]: https://github.com/bytedance/deer-flow/pull/6975
[#6977]: https://github.com/bytedance/deer-flow/pull/6977
[#6980]: https://github.com/bytedance/deer-flow/pull/6980
[#6981]: https://github.com/bytedance/deer-flow/pull/6981
[#6984]: https://github.com/bytedance/deer-flow/pull/6984
[#6988]: https://github.com/bytedance/deer-flow/pull/6988
[#6990]: https://github.com/bytedance/deer-flow/pull/6990
[#6991]: https://github.com/bytedance/deer-flow/pull/6991
[#6992]: https://github.com/bytedance/deer-flow/pull/6992
[#6995]: https://github.com/bytedance/deer-flow/pull/6995
[#6998]: https://github.com/bytedance/deer-flow/pull/6998
[#7001]: https://github.com/bytedance/deer-flow/pull/7001
[#7002]: https://github.com/bytedance/deer-flow/pull/7002
[#7004]: https://github.com/bytedance/deer-flow/pull/7004
[#7006]: https://github.com/bytedance/deer-flow/pull/7006
[#7014]: https://github.com/bytedance/deer-flow/pull/7014
[#7016]: https://github.com/bytedance/deer-flow/pull/7016
[#7017]: https://github.com/bytedance/deer-flow/pull/7017
[#7018]: https://github.com/bytedance/deer-flow/pull/7018
[#7020]: https://github.com/bytedance/deer-flow/pull/7020
[#7022]: https://github.com/bytedance/deer-flow/issues/7022
[#7023]: https://github.com/bytedance/deer-flow/pull/7023
[#7024]: https://github.com/bytedance/deer-flow/pull/7024
[#7031]: https://github.com/bytedance/deer-flow/pull/7031
[#7033]: https://github.com/bytedance/deer-flow/pull/7033
[#7035]: https://github.com/bytedance/deer-flow/pull/7035
[#7037]: https://github.com/bytedance/deer-flow/pull/7037
[#7039]: https://github.com/bytedance/deer-flow/pull/7039
[#7040]: https://github.com/bytedance/deer-flow/pull/7040
[#7042]: https://github.com/bytedance/deer-flow/pull/7042
[#7043]: https://github.com/bytedance/deer-flow/pull/7043
[#7045]: https://github.com/bytedance/deer-flow/pull/7045
[#7048]: https://github.com/bytedance/deer-flow/pull/7048
[#7049]: https://github.com/bytedance/deer-flow/pull/7049
[#7051]: https://github.com/bytedance/deer-flow/pull/7051
[#7053]: https://github.com/bytedance/deer-flow/pull/7053
[#7054]: https://github.com/bytedance/deer-flow/pull/7054
[#7057]: https://github.com/bytedance/deer-flow/pull/7057
[#7058]: https://github.com/bytedance/deer-flow/pull/7058
[#7059]: https://github.com/bytedance/deer-flow/pull/7059
[#7061]: https://github.com/bytedance/deer-flow/pull/7061
[#7065]: https://github.com/bytedance/deer-flow/pull/7065
[#7071]: https://github.com/bytedance/deer-flow/pull/7071
[#7074]: https://github.com/bytedance/deer-flow/pull/7074
[#7075]: https://github.com/bytedance/deer-flow/pull/7075
[#7076]: https://github.com/bytedance/deer-flow/pull/7076
[#7078]: https://github.com/bytedance/deer-flow/pull/7078
[#7081]: https://github.com/bytedance/deer-flow/pull/7081
[#7084]: https://github.com/bytedance/deer-flow/pull/7084
[#7088]: https://github.com/bytedance/deer-flow/pull/7088
[#7092]: https://github.com/bytedance/deer-flow/pull/7092
[#7093]: https://github.com/bytedance/deer-flow/pull/7093
[#7099]: https://github.com/bytedance/deer-flow/pull/7099
[#7102]: https://github.com/bytedance/deer-flow/pull/7102
[#7104]: https://github.com/bytedance/deer-flow/pull/7104
[#7106]: https://github.com/bytedance/deer-flow/pull/7106
[#7108]: https://github.com/bytedance/deer-flow/pull/7108
[#7110]: https://github.com/bytedance/deer-flow/pull/7110
[#7112]: https://github.com/bytedance/deer-flow/pull/7112
[#7115]: https://github.com/bytedance/deer-flow/pull/7115
[#7116]: https://github.com/bytedance/deer-flow/pull/7116
[#7117]: https://github.com/bytedance/deer-flow/pull/7117
[#7122]: https://github.com/bytedance/deer-flow/pull/7122
[#7123]: https://github.com/bytedance/deer-flow/pull/7123
[#7127]: https://github.com/bytedance/deer-flow/pull/7127
[#7128]: https://github.com/bytedance/deer-flow/pull/7128
[#7132]: https://github.com/bytedance/deer-flow/pull/7132
[#7134]: https://github.com/bytedance/deer-flow/pull/7134
[#7136]: https://github.com/bytedance/deer-flow/pull/7136
[#7138]: https://github.com/bytedance/deer-flow/pull/7138
[#7140]: https://github.com/bytedance/deer-flow/pull/7140
[#7141]: https://github.com/bytedance/deer-flow/pull/7141
[#7144]: https://github.com/bytedance/deer-flow/pull/7144
[#7148]: https://github.com/bytedance/deer-flow/pull/7148
[#7150]: https://github.com/bytedance/deer-flow/pull/7150
[#7151]: https://github.com/bytedance/deer-flow/pull/7151
[#7152]: https://github.com/bytedance/deer-flow/pull/7152
[#7153]: https://github.com/bytedance/deer-flow/pull/7153
[#7154]: https://github.com/bytedance/deer-flow/pull/7154
[#7155]: https://github.com/bytedance/deer-flow/pull/7155
[#7159]: https://github.com/bytedance/deer-flow/pull/7159
[#7161]: https://github.com/bytedance/deer-flow/pull/7161
[#7163]: https://github.com/bytedance/deer-flow/pull/7163
[#7164]: https://github.com/bytedance/deer-flow/pull/7164
[#7165]: https://github.com/bytedance/deer-flow/pull/7165
[#7167]: https://github.com/bytedance/deer-flow/pull/7167
[#7169]: https://github.com/bytedance/deer-flow/pull/7169
[#7170]: https://github.com/bytedance/deer-flow/pull/7170
[#7172]: https://github.com/bytedance/deer-flow/pull/7172
[#7175]: https://github.com/bytedance/deer-flow/pull/7175
[#7180]: https://github.com/bytedance/deer-flow/pull/7180
[#7182]: https://github.com/bytedance/deer-flow/pull/7182
[#7183]: https://github.com/bytedance/deer-flow/pull/7183
[#7186]: https://github.com/bytedance/deer-flow/pull/7186
[#7189]: https://github.com/bytedance/deer-flow/pull/7189
[#7193]: https://github.com/bytedance/deer-flow/pull/7193
[#7196]: https://github.com/bytedance/deer-flow/pull/7196
[#7198]: https://github.com/bytedance/deer-flow/pull/7198
[#7200]: https://github.com/bytedance/deer-flow/pull/7200
[#7202]: https://github.com/bytedance/deer-flow/pull/7202
[#7203]: https://github.com/bytedance/deer-flow/pull/7203
[#7205]: https://github.com/bytedance/deer-flow/pull/7205
[#7207]: https://github.com/bytedance/deer-flow/pull/7207
[#7209]: https://github.com/bytedance/deer-flow/pull/7209
[#7213]: https://github.com/bytedance/deer-flow/pull/7213
[#7214]: https://github.com/bytedance/deer-flow/pull/7214
[#7217]: https://github.com/bytedance/deer-flow/pull/7217
[#7221]: https://github.com/bytedance/deer-flow/pull/7221
[#7228]: https://github.com/bytedance/deer-flow/pull/7228
[#7229]: https://github.com/bytedance/deer-flow/pull/7229
[#7231]: https://github.com/bytedance/deer-flow/pull/7231
[#7233]: https://github.com/bytedance/deer-flow/pull/7233
[#7234]: https://github.com/bytedance/deer-flow/pull/7234
[#7236]: https://github.com/bytedance/deer-flow/pull/7236
[#7238]: https://github.com/bytedance/deer-flow/pull/7238
[#7239]: https://github.com/bytedance/deer-flow/pull/7239
[#7240]: https://github.com/bytedance/deer-flow/pull/7240
[#7245]: https://github.com/bytedance/deer-flow/pull/7245
[#7247]: https://github.com/bytedance/deer-flow/pull/7247
[#7249]: https://github.com/bytedance/deer-flow/pull/7249
[#7251]: https://github.com/bytedance/deer-flow/pull/7251
[#7253]: https://github.com/bytedance/deer-flow/pull/7253
[#7254]: https://github.com/bytedance/deer-flow/pull/7254
[#7255]: https://github.com/bytedance/deer-flow/pull/7255
[#7256]: https://github.com/bytedance/deer-flow/pull/7256
[#7257]: https://github.com/bytedance/deer-flow/pull/7257
[#7258]: https://github.com/bytedance/deer-flow/pull/7258
[#7259]: https://github.com/bytedance/deer-flow/pull/7259
[#7261]: https://github.com/bytedance/deer-flow/pull/7261
[#7264]: https://github.com/bytedance/deer-flow/pull/7264
[#7266]: https://github.com/bytedance/deer-flow/pull/7266
[#7269]: https://github.com/bytedance/deer-flow/pull/7269
[#7271]: https://github.com/bytedance/deer-flow/pull/7271
[#7273]: https://github.com/bytedance/deer-flow/pull/7273
[#7274]: https://github.com/bytedance/deer-flow/pull/7274
[#7277]: https://github.com/bytedance/deer-flow/pull/7277
[#7279]: https://github.com/bytedance/deer-flow/pull/7279
[#7281]: https://github.com/bytedance/deer-flow/pull/7281
[#7284]: https://github.com/bytedance/deer-flow/pull/7284
[#7286]: https://github.com/bytedance/deer-flow/pull/7286
[#7289]: https://github.com/bytedance/deer-flow/pull/7289
[#7290]: https://github.com/bytedance/deer-flow/pull/7290
[#7291]: https://github.com/bytedance/deer-flow/pull/7291
[#7293]: https://github.com/bytedance/deer-flow/pull/7293
[#7294]: https://github.com/bytedance/deer-flow/pull/7294
[#7295]: https://github.com/bytedance/deer-flow/pull/7295
[#7297]: https://github.com/bytedance/deer-flow/pull/7297
[#7299]: https://github.com/bytedance/deer-flow/pull/7299
[#7301]: https://github.com/bytedance/deer-flow/pull/7301
[#7304]: https://github.com/bytedance/deer-flow/pull/7304
[#7305]: https://github.com/bytedance/deer-flow/pull/7305
[#7306]: https://github.com/bytedance/deer-flow/pull/7306
[#7307]: https://github.com/bytedance/deer-flow/pull/7307
[#7308]: https://github.com/bytedance/deer-flow/pull/7308
[#7311]: https://github.com/bytedance/deer-flow/pull/7311
[#7312]: https://github.com/bytedance/deer-flow/pull/7312
[#7313]: https://github.com/bytedance/deer-flow/pull/7313
[#7319]: https://github.com/bytedance/deer-flow/issues/7319
[#7325]: https://github.com/bytedance/deer-flow/pull/7325
[#7326]: https://github.com/bytedance/deer-flow/pull/7326
[#7328]: https://github.com/bytedance/deer-flow/pull/7328
[#7329]: https://github.com/bytedance/deer-flow/pull/7329
[#7333]: https://github.com/bytedance/deer-flow/pull/7333
[#7334]: https://github.com/bytedance/deer-flow/pull/7334
[#7338]: https://github.com/bytedance/deer-flow/pull/7338
[#7340]: https://github.com/bytedance/deer-flow/pull/7340
[#7342]: https://github.com/bytedance/deer-flow/pull/7342
[#7345]: https://github.com/bytedance/deer-flow/pull/7345
[#7347]: https://github.com/bytedance/deer-flow/pull/7347
[#7348]: https://github.com/bytedance/deer-flow/pull/7348
[#7349]: https://github.com/bytedance/deer-flow/pull/7349
[#7350]: https://github.com/bytedance/deer-flow/pull/7350
[#7351]: https://github.com/bytedance/deer-flow/pull/7351
[#7352]: https://github.com/bytedance/deer-flow/pull/7352
[#7353]: https://github.com/bytedance/deer-flow/pull/7353
[#7354]: https://github.com/bytedance/deer-flow/pull/7354
[#7355]: https://github.com/bytedance/deer-flow/pull/7355
[#7356]: https://github.com/bytedance/deer-flow/pull/7356
[#7357]: https://github.com/bytedance/deer-flow/pull/7357
[#7358]: https://github.com/bytedance/deer-flow/pull/7358
[#7360]: https://github.com/bytedance/deer-flow/pull/7360
[#7362]: https://github.com/bytedance/deer-flow/pull/7362
[#7363]: https://github.com/bytedance/deer-flow/pull/7363
[#7364]: https://github.com/bytedance/deer-flow/pull/7364
[#7369]: https://github.com/bytedance/deer-flow/pull/7369
[#7370]: https://github.com/bytedance/deer-flow/pull/7370
[#7371]: https://github.com/bytedance/deer-flow/pull/7371
[#7372]: https://github.com/bytedance/deer-flow/pull/7372
[#7374]: https://github.com/bytedance/deer-flow/pull/7374
[#7377]: https://github.com/bytedance/deer-flow/pull/7377
[#7378]: https://github.com/bytedance/deer-flow/pull/7378
[#7383]: https://github.com/bytedance/deer-flow/pull/7383
[#7384]: https://github.com/bytedance/deer-flow/pull/7384
[#7388]: https://github.com/bytedance/deer-flow/pull/7388
[#7390]: https://github.com/bytedance/deer-flow/pull/7390
[#7391]: https://github.com/bytedance/deer-flow/pull/7391
[#7393]: https://github.com/bytedance/deer-flow/pull/7393
[#7394]: https://github.com/bytedance/deer-flow/pull/7394
[#7395]: https://github.com/bytedance/deer-flow/pull/7395
[#7397]: https://github.com/bytedance/deer-flow/pull/7397
[#7399]: https://github.com/bytedance/deer-flow/pull/7399
[#7400]: https://github.com/bytedance/deer-flow/pull/7400
[#7404]: https://github.com/bytedance/deer-flow/pull/7404
[#7407]: https://github.com/bytedance/deer-flow/pull/7407
[#7409]: https://github.com/bytedance/deer-flow/pull/7409
[#7410]: https://github.com/bytedance/deer-flow/pull/7410
[#7411]: https://github.com/bytedance/deer-flow/pull/7411
[#7412]: https://github.com/bytedance/deer-flow/pull/7412
[#7417]: https://github.com/bytedance/deer-flow/pull/7417
[#7418]: https://github.com/bytedance/deer-flow/pull/7418
[#7423]: https://github.com/bytedance/deer-flow/pull/7423
[#7428]: https://github.com/bytedance/deer-flow/pull/7428
[#7429]: https://github.com/bytedance/deer-flow/pull/7429
[#7430]: https://github.com/bytedance/deer-flow/pull/7430
[#7432]: https://github.com/bytedance/deer-flow/pull/7432
[#7440]: https://github.com/bytedance/deer-flow/pull/7440
[#7441]: https://github.com/bytedance/deer-flow/pull/7441
[#7442]: https://github.com/bytedance/deer-flow/pull/7442
[#7443]: https://github.com/bytedance/deer-flow/pull/7443
[#7445]: https://github.com/bytedance/deer-flow/pull/7445
[#7446]: https://github.com/bytedance/deer-flow/pull/7446
[#7448]: https://github.com/bytedance/deer-flow/pull/7448
[#7449]: https://github.com/bytedance/deer-flow/pull/7449
[#7450]: https://github.com/bytedance/deer-flow/pull/7450
[#7452]: https://github.com/bytedance/deer-flow/pull/7452
[#7453]: https://github.com/bytedance/deer-flow/pull/7453
[#7455]: https://github.com/bytedance/deer-flow/pull/7455
[#7456]: https://github.com/bytedance/deer-flow/pull/7456
[#7458]: https://github.com/bytedance/deer-flow/pull/7458
[#7462]: https://github.com/bytedance/deer-flow/pull/7462
[#7465]: https://github.com/bytedance/deer-flow/pull/7465
[#7467]: https://github.com/bytedance/deer-flow/pull/7467
[#7473]: https://github.com/bytedance/deer-flow/pull/7473
[#7474]: https://github.com/bytedance/deer-flow/pull/7474
[#7483]: https://github.com/bytedance/deer-flow/pull/7483
[#7484]: https://github.com/bytedance/deer-flow/pull/7484
[#7485]: https://github.com/bytedance/deer-flow/pull/7485
[#7489]: https://github.com/bytedance/deer-flow/pull/7489
[#7492]: https://github.com/bytedance/deer-flow/pull/7492
[#7496]: https://github.com/bytedance/deer-flow/pull/7496
[#7498]: https://github.com/bytedance/deer-flow/pull/7498
[#7499]: https://github.com/bytedance/deer-flow/pull/7499
[#7500]: https://github.com/bytedance/deer-flow/pull/7500
[#7501]: https://github.com/bytedance/deer-flow/pull/7501
[#7503]: https://github.com/bytedance/deer-flow/pull/7503
[#7504]: https://github.com/bytedance/deer-flow/pull/7504
[#7505]: https://github.com/bytedance/deer-flow/pull/7505
[#7507]: https://github.com/bytedance/deer-flow/pull/7507
[#7510]: https://github.com/bytedance/deer-flow/pull/7510
[#7511]: https://github.com/bytedance/deer-flow/pull/7511
[#7512]: https://github.com/bytedance/deer-flow/pull/7512
[#7513]: https://github.com/bytedance/deer-flow/pull/7513
[#7516]: https://github.com/bytedance/deer-flow/pull/7516
[#7517]: https://github.com/bytedance/deer-flow/pull/7517
[#7518]: https://github.com/bytedance/deer-flow/pull/7518
[#7521]: https://github.com/bytedance/deer-flow/pull/7521
[#7530]: https://github.com/bytedance/deer-flow/pull/7530
[#7532]: https://github.com/bytedance/deer-flow/pull/7532
[#7542]: https://github.com/bytedance/deer-flow/pull/7542
[#7543]: https://github.com/bytedance/deer-flow/pull/7543
[#7546]: https://github.com/bytedance/deer-flow/pull/7546
[#7548]: https://github.com/bytedance/deer-flow/pull/7548
[#7553]: https://github.com/bytedance/deer-flow/pull/7553
[#7554]: https://github.com/bytedance/deer-flow/pull/7554
[#7555]: https://github.com/bytedance/deer-flow/pull/7555
[#7556]: https://github.com/bytedance/deer-flow/pull/7556
[#7557]: https://github.com/bytedance/deer-flow/pull/7557
[#7560]: https://github.com/bytedance/deer-flow/pull/7560
[#7561]: https://github.com/bytedance/deer-flow/pull/7561
[#7564]: https://github.com/bytedance/deer-flow/pull/7564
[#7566]: https://github.com/bytedance/deer-flow/pull/7566
[#7567]: https://github.com/bytedance/deer-flow/pull/7567
[#7569]: https://github.com/bytedance/deer-flow/pull/7569
[#7572]: https://github.com/bytedance/deer-flow/pull/7572
[#7576]: https://github.com/bytedance/deer-flow/pull/7576
[#7579]: https://github.com/bytedance/deer-flow/pull/7579
[#7580]: https://github.com/bytedance/deer-flow/pull/7580
[#7582]: https://github.com/bytedance/deer-flow/pull/7582
[#7583]: https://github.com/bytedance/deer-flow/pull/7583
[#7585]: https://github.com/bytedance/deer-flow/pull/7585
[#7586]: https://github.com/bytedance/deer-flow/pull/7586
[#7588]: https://github.com/bytedance/deer-flow/pull/7588
[#7589]: https://github.com/bytedance/deer-flow/pull/7589
[#7591]: https://github.com/bytedance/deer-flow/pull/7591
[#7593]: https://github.com/bytedance/deer-flow/pull/7593
[#7594]: https://github.com/bytedance/deer-flow/pull/7594
[#7595]: https://github.com/bytedance/deer-flow/pull/7595
[#7597]: https://github.com/bytedance/deer-flow/pull/7597
[#7604]: https://github.com/bytedance/deer-flow/pull/7604
[#7605]: https://github.com/bytedance/deer-flow/pull/7605
[#7606]: https://github.com/bytedance/deer-flow/pull/7606
[#7609]: https://github.com/bytedance/deer-flow/pull/7609
[#7611]: https://github.com/bytedance/deer-flow/pull/7611
[#7612]: https://github.com/bytedance/deer-flow/pull/7612
[#7617]: https://github.com/bytedance/deer-flow/pull/7617
[#7619]: https://github.com/bytedance/deer-flow/pull/7619
[#7622]: https://github.com/bytedance/deer-flow/pull/7622
[#7628]: https://github.com/bytedance/deer-flow/pull/7628
[#7631]: https://github.com/bytedance/deer-flow/pull/7631
[#7636]: https://github.com/bytedance/deer-flow/pull/7636
[#7638]: https://github.com/bytedance/deer-flow/pull/7638
[#7642]: https://github.com/bytedance/deer-flow/pull/7642
[#7643]: https://github.com/bytedance/deer-flow/pull/7643
[#7644]: https://github.com/bytedance/deer-flow/pull/7644
[#7650]: https://github.com/bytedance/deer-flow/pull/7650
[#7651]: https://github.com/bytedance/deer-flow/pull/7651
[#7654]: https://github.com/bytedance/deer-flow/pull/7654
[#7659]: https://github.com/bytedance/deer-flow/pull/7659
[#7660]: https://github.com/bytedance/deer-flow/pull/7660
[#7661]: https://github.com/bytedance/deer-flow/pull/7661
[#7662]: https://github.com/bytedance/deer-flow/pull/7662
[#7664]: https://github.com/bytedance/deer-flow/pull/7664
[#7665]: https://github.com/bytedance/deer-flow/pull/7665
[#7668]: https://github.com/bytedance/deer-flow/pull/7668
[#7670]: https://github.com/bytedance/deer-flow/pull/7670
[#7672]: https://github.com/bytedance/deer-flow/pull/7672
[#7674]: https://github.com/bytedance/deer-flow/pull/7674
[#7677]: https://github.com/bytedance/deer-flow/pull/7677
[#7679]: https://github.com/bytedance/deer-flow/pull/7679
[#7683]: https://github.com/bytedance/deer-flow/pull/7683
[#7684]: https://github.com/bytedance/deer-flow/pull/7684
[#7686]: https://github.com/bytedance/deer-flow/pull/7686
[#7687]: https://github.com/bytedance/deer-flow/pull/7687
[#7691]: https://github.com/bytedance/deer-flow/pull/7691
[#7700]: https://github.com/bytedance/deer-flow/pull/7700
[#7701]: https://github.com/bytedance/deer-flow/pull/7701
[#7703]: https://github.com/bytedance/deer-flow/pull/7703
[#7705]: https://github.com/bytedance/deer-flow/pull/7705
[#7707]: https://github.com/bytedance/deer-flow/pull/7707
[#7709]: https://github.com/bytedance/deer-flow/pull/7709
[#7715]: https://github.com/bytedance/deer-flow/pull/7715
[#7721]: https://github.com/bytedance/deer-flow/pull/7721
[#7723]: https://github.com/bytedance/deer-flow/pull/7723
[#7727]: https://github.com/bytedance/deer-flow/pull/7727
[#7729]: https://github.com/bytedance/deer-flow/pull/7729
[#7731]: https://github.com/bytedance/deer-flow/pull/7731
[#7732]: https://github.com/bytedance/deer-flow/pull/7732
[#7733]: https://github.com/bytedance/deer-flow/pull/7733
[#7736]: https://github.com/bytedance/deer-flow/pull/7736
[#7738]: https://github.com/bytedance/deer-flow/pull/7738
[#7741]: https://github.com/bytedance/deer-flow/pull/7741
[#7742]: https://github.com/bytedance/deer-flow/pull/7742
[#7743]: https://github.com/bytedance/deer-flow/pull/7743
[#7745]: https://github.com/bytedance/deer-flow/pull/7745
[#7746]: https://github.com/bytedance/deer-flow/pull/7746
[#7750]: https://github.com/bytedance/deer-flow/pull/7750
[#7751]: https://github.com/bytedance/deer-flow/pull/7751
[#7753]: https://github.com/bytedance/deer-flow/pull/7753
[#7755]: https://github.com/bytedance/deer-flow/pull/7755
[#7758]: https://github.com/bytedance/deer-flow/pull/7758
[#7762]: https://github.com/bytedance/deer-flow/pull/7762
[#7764]: https://github.com/bytedance/deer-flow/pull/7764
[#7766]: https://github.com/bytedance/deer-flow/pull/7766
[#7767]: https://github.com/bytedance/deer-flow/pull/7767
[#7768]: https://github.com/bytedance/deer-flow/pull/7768
[#7769]: https://github.com/bytedance/deer-flow/pull/7769
[#7772]: https://github.com/bytedance/deer-flow/pull/7772
[#7774]: https://github.com/bytedance/deer-flow/pull/7774
[#7776]: https://github.com/bytedance/deer-flow/pull/7776
[#7781]: https://github.com/bytedance/deer-flow/pull/7781
[#7782]: https://github.com/bytedance/deer-flow/pull/7782
[#7788]: https://github.com/bytedance/deer-flow/pull/7788
[#7790]: https://github.com/bytedance/deer-flow/pull/7790
[#7792]: https://github.com/bytedance/deer-flow/pull/7792
[#7794]: https://github.com/bytedance/deer-flow/pull/7794
[#7796]: https://github.com/bytedance/deer-flow/pull/7796
[#7798]: https://github.com/bytedance/deer-flow/pull/7798
[#7800]: https://github.com/bytedance/deer-flow/pull/7800
[#7803]: https://github.com/bytedance/deer-flow/pull/7803
[#7804]: https://github.com/bytedance/deer-flow/pull/7804
[#7813]: https://github.com/bytedance/deer-flow/pull/7813
[#7815]: https://github.com/bytedance/deer-flow/pull/7815
[#7817]: https://github.com/bytedance/deer-flow/pull/7817
[#7822]: https://github.com/bytedance/deer-flow/pull/7822
[#7825]: https://github.com/bytedance/deer-flow/pull/7825
[#7831]: https://github.com/bytedance/deer-flow/pull/7831
[#7833]: https://github.com/bytedance/deer-flow/pull/7833
[#7837]: https://github.com/bytedance/deer-flow/pull/7837
[#7839]: https://github.com/bytedance/deer-flow/pull/7839
[#7841]: https://github.com/bytedance/deer-flow/pull/7841
[#7845]: https://github.com/bytedance/deer-flow/pull/7845
[#7849]: https://github.com/bytedance/deer-flow/pull/7849
[#7854]: https://github.com/bytedance/deer-flow/pull/7854
[#7859]: https://github.com/bytedance/deer-flow/pull/7859
[#7861]: https://github.com/bytedance/deer-flow/pull/7861
[#7864]: https://github.com/bytedance/deer-flow/pull/7864
[#7868]: https://github.com/bytedance/deer-flow/pull/7868
[#7870]: https://github.com/bytedance/deer-flow/pull/7870
[#7871]: https://github.com/bytedance/deer-flow/pull/7871
[#7874]: https://github.com/bytedance/deer-flow/pull/7874
[#7877]: https://github.com/bytedance/deer-flow/pull/7877
[#7887]: https://github.com/bytedance/deer-flow/pull/7887
[#7888]: https://github.com/bytedance/deer-flow/pull/7888
[#7889]: https://github.com/bytedance/deer-flow/pull/7889
[#7890]: https://github.com/bytedance/deer-flow/pull/7890
[#7892]: https://github.com/bytedance/deer-flow/pull/7892
[#7898]: https://github.com/bytedance/deer-flow/pull/7898
[#7899]: https://github.com/bytedance/deer-flow/pull/7899
[#7900]: https://github.com/bytedance/deer-flow/pull/7900
[#7902]: https://github.com/bytedance/deer-flow/pull/7902
[#7903]: https://github.com/bytedance/deer-flow/pull/7903
[#7904]: https://github.com/bytedance/deer-flow/pull/7904
[#7905]: https://github.com/bytedance/deer-flow/pull/7905
[#7906]: https://github.com/bytedance/deer-flow/pull/7906
[#7907]: https://github.com/bytedance/deer-flow/pull/7907
[#7909]: https://github.com/bytedance/deer-flow/pull/7909
[#7913]: https://github.com/bytedance/deer-flow/pull/7913
[#7914]: https://github.com/bytedance/deer-flow/pull/7914
[#7917]: https://github.com/bytedance/deer-flow/pull/7917
[#7921]: https://github.com/bytedance/deer-flow/pull/7921
[#7922]: https://github.com/bytedance/deer-flow/pull/7922
[#7928]: https://github.com/bytedance/deer-flow/pull/7928
[#7929]: https://github.com/bytedance/deer-flow/pull/7929
[#7931]: https://github.com/bytedance/deer-flow/pull/7931
[#7932]: https://github.com/bytedance/deer-flow/pull/7932
[#7933]: https://github.com/bytedance/deer-flow/pull/7933
[#7936]: https://github.com/bytedance/deer-flow/pull/7936
[#7941]: https://github.com/bytedance/deer-flow/pull/7941
[#7942]: https://github.com/bytedance/deer-flow/pull/7942
[#7944]: https://github.com/bytedance/deer-flow/pull/7944
[#7945]: https://github.com/bytedance/deer-flow/issues/7945
[#7948]: https://github.com/bytedance/deer-flow/pull/7948
[#7950]: https://github.com/bytedance/deer-flow/pull/7950
[#7952]: https://github.com/bytedance/deer-flow/pull/7952
[#7953]: https://github.com/bytedance/deer-flow/issues/7953
[#7955]: https://github.com/bytedance/deer-flow/pull/7955
[#7956]: https://github.com/bytedance/deer-flow/pull/7956
[#7957]: https://github.com/bytedance/deer-flow/pull/7957
[#7958]: https://github.com/bytedance/deer-flow/pull/7958
[#7959]: https://github.com/bytedance/deer-flow/pull/7959
[#7961]: https://github.com/bytedance/deer-flow/pull/7961
[#7963]: https://github.com/bytedance/deer-flow/pull/7963
[#7965]: https://github.com/bytedance/deer-flow/pull/7965
[#7966]: https://github.com/bytedance/deer-flow/pull/7966
[#7967]: https://github.com/bytedance/deer-flow/pull/7967
[#7968]: https://github.com/bytedance/deer-flow/pull/7968
[#7971]: https://github.com/bytedance/deer-flow/pull/7971
[#7978]: https://github.com/bytedance/deer-flow/pull/7978
[#7979]: https://github.com/bytedance/deer-flow/pull/7979
[#7981]: https://github.com/bytedance/deer-flow/pull/7981
[#7982]: https://github.com/bytedance/deer-flow/pull/7982
[#7985]: https://github.com/bytedance/deer-flow/pull/7985
[#7986]: https://github.com/bytedance/deer-flow/pull/7986
[#7988]: https://github.com/bytedance/deer-flow/pull/7988
[#7990]: https://github.com/bytedance/deer-flow/pull/7990
[#7992]: https://github.com/bytedance/deer-flow/pull/7992
[#7993]: https://github.com/bytedance/deer-flow/pull/7993
[#7998]: https://github.com/bytedance/deer-flow/issues/7998
[#7999]: https://github.com/bytedance/deer-flow/pull/7999
[#8001]: https://github.com/bytedance/deer-flow/pull/8001
[#8004]: https://github.com/bytedance/deer-flow/pull/8004
[#8005]: https://github.com/bytedance/deer-flow/pull/8005
[#8006]: https://github.com/bytedance/deer-flow/pull/8006
[#8008]: https://github.com/bytedance/deer-flow/pull/8008
[#8009]: https://github.com/bytedance/deer-flow/pull/8009
[#8011]: https://github.com/bytedance/deer-flow/pull/8011
[#8012]: https://github.com/bytedance/deer-flow/pull/8012
[#8014]: https://github.com/bytedance/deer-flow/pull/8014
[#8017]: https://github.com/bytedance/deer-flow/pull/8017
[#8019]: https://github.com/bytedance/deer-flow/pull/8019
[#8020]: https://github.com/bytedance/deer-flow/pull/8020
[#8022]: https://github.com/bytedance/deer-flow/pull/8022
[#8025]: https://github.com/bytedance/deer-flow/pull/8025
[#8027]: https://github.com/bytedance/deer-flow/pull/8027
[#8029]: https://github.com/bytedance/deer-flow/pull/8029
[#8031]: https://github.com/bytedance/deer-flow/pull/8031
[#8032]: https://github.com/bytedance/deer-flow/pull/8032
[#8033]: https://github.com/bytedance/deer-flow/pull/8033
[#8036]: https://github.com/bytedance/deer-flow/pull/8036
[#8038]: https://github.com/bytedance/deer-flow/pull/8038
[#8041]: https://github.com/bytedance/deer-flow/pull/8041
[#8042]: https://github.com/bytedance/deer-flow/pull/8042
[#8043]: https://github.com/bytedance/deer-flow/pull/8043
[#8046]: https://github.com/bytedance/deer-flow/pull/8046
[#8047]: https://github.com/bytedance/deer-flow/pull/8047
[#8048]: https://github.com/bytedance/deer-flow/pull/8048
[#8050]: https://github.com/bytedance/deer-flow/pull/8050
[#8053]: https://github.com/bytedance/deer-flow/pull/8053
[#8056]: https://github.com/bytedance/deer-flow/pull/8056
[#8057]: https://github.com/bytedance/deer-flow/pull/8057
[#8058]: https://github.com/bytedance/deer-flow/pull/8058
[#8061]: https://github.com/bytedance/deer-flow/pull/8061
[#8064]: https://github.com/bytedance/deer-flow/pull/8064
[#8066]: https://github.com/bytedance/deer-flow/pull/8066
[#8068]: https://github.com/bytedance/deer-flow/pull/8068
[#8069]: https://github.com/bytedance/deer-flow/issues/8069
[#8071]: https://github.com/bytedance/deer-flow/issues/8071
[#8072]: https://github.com/bytedance/deer-flow/pull/8072
[#8073]: https://github.com/bytedance/deer-flow/pull/8073
[#8076]: https://github.com/bytedance/deer-flow/pull/8076
[#8077]: https://github.com/bytedance/deer-flow/pull/8077
[#8079]: https://github.com/bytedance/deer-flow/pull/8079
[#8080]: https://github.com/bytedance/deer-flow/pull/8080
[#8083]: https://github.com/bytedance/deer-flow/pull/8083
[#8084]: https://github.com/bytedance/deer-flow/pull/8084
[#8087]: https://github.com/bytedance/deer-flow/pull/8087
[#8089]: https://github.com/bytedance/deer-flow/pull/8089
[#8091]: https://github.com/bytedance/deer-flow/pull/8091
[#8103]: https://github.com/bytedance/deer-flow/pull/8103
[#8104]: https://github.com/bytedance/deer-flow/pull/8104
[#8109]: https://github.com/bytedance/deer-flow/pull/8109
[#8113]: https://github.com/bytedance/deer-flow/pull/8113
[#8114]: https://github.com/bytedance/deer-flow/pull/8114
[#8117]: https://github.com/bytedance/deer-flow/pull/8117
[#8118]: https://github.com/bytedance/deer-flow/pull/8118
[#8120]: https://github.com/bytedance/deer-flow/pull/8120
[#8123]: https://github.com/bytedance/deer-flow/pull/8123
[#8126]: https://github.com/bytedance/deer-flow/pull/8126
[#8128]: https://github.com/bytedance/deer-flow/pull/8128
[#8131]: https://github.com/bytedance/deer-flow/pull/8131
[#8132]: https://github.com/bytedance/deer-flow/pull/8132
[#8134]: https://github.com/bytedance/deer-flow/pull/8134
[#8135]: https://github.com/bytedance/deer-flow/pull/8135
[#8136]: https://github.com/bytedance/deer-flow/pull/8136
[#8137]: https://github.com/bytedance/deer-flow/pull/8137
[#8139]: https://github.com/bytedance/deer-flow/pull/8139
[#8144]: https://github.com/bytedance/deer-flow/pull/8144
[#8146]: https://github.com/bytedance/deer-flow/pull/8146
[#8151]: https://github.com/bytedance/deer-flow/pull/8151
[#8152]: https://github.com/bytedance/deer-flow/pull/8152
[#8153]: https://github.com/bytedance/deer-flow/pull/8153
[#8161]: https://github.com/bytedance/deer-flow/pull/8161
[#8162]: https://github.com/bytedance/deer-flow/pull/8162
[#8164]: https://github.com/bytedance/deer-flow/pull/8164
[#8167]: https://github.com/bytedance/deer-flow/pull/8167
[#8168]: https://github.com/bytedance/deer-flow/issues/8168
[#8170]: https://github.com/bytedance/deer-flow/pull/8170
[#8171]: https://github.com/bytedance/deer-flow/pull/8171
[#8174]: https://github.com/bytedance/deer-flow/pull/8174
[#8176]: https://github.com/bytedance/deer-flow/pull/8176
[#8183]: https://github.com/bytedance/deer-flow/pull/8183
[#8184]: https://github.com/bytedance/deer-flow/pull/8184
[#8185]: https://github.com/bytedance/deer-flow/pull/8185
[#8188]: https://github.com/bytedance/deer-flow/pull/8188
[#8189]: https://github.com/bytedance/deer-flow/pull/8189
[#8190]: https://github.com/bytedance/deer-flow/pull/8190
[#8191]: https://github.com/bytedance/deer-flow/pull/8191
[#8192]: https://github.com/bytedance/deer-flow/pull/8192
[#8194]: https://github.com/bytedance/deer-flow/pull/8194
[#8200]: https://github.com/bytedance/deer-flow/pull/8200
[#8203]: https://github.com/bytedance/deer-flow/pull/8203
[#8205]: https://github.com/bytedance/deer-flow/pull/8205
[#8206]: https://github.com/bytedance/deer-flow/pull/8206
[#8207]: https://github.com/bytedance/deer-flow/pull/8207
[#8209]: https://github.com/bytedance/deer-flow/pull/8209
[#8210]: https://github.com/bytedance/deer-flow/pull/8210
[#8211]: https://github.com/bytedance/deer-flow/pull/8211
[#8212]: https://github.com/bytedance/deer-flow/pull/8212
[#8213]: https://github.com/bytedance/deer-flow/pull/8213
[#8215]: https://github.com/bytedance/deer-flow/pull/8215
[#8216]: https://github.com/bytedance/deer-flow/pull/8216
[#8231]: https://github.com/bytedance/deer-flow/pull/8231
[#8232]: https://github.com/bytedance/deer-flow/pull/8232
[#8235]: https://github.com/bytedance/deer-flow/pull/8235
[#8237]: https://github.com/bytedance/deer-flow/pull/8237
[#8242]: https://github.com/bytedance/deer-flow/pull/8242
[#8243]: https://github.com/bytedance/deer-flow/pull/8243
[#8244]: https://github.com/bytedance/deer-flow/pull/8244
[#8248]: https://github.com/bytedance/deer-flow/pull/8248
[#8250]: https://github.com/bytedance/deer-flow/pull/8250
[#8251]: https://github.com/bytedance/deer-flow/pull/8251
[#8252]: https://github.com/bytedance/deer-flow/pull/8252
[#8254]: https://github.com/bytedance/deer-flow/pull/8254
[#8256]: https://github.com/bytedance/deer-flow/pull/8256
[#8261]: https://github.com/bytedance/deer-flow/pull/8261
[#8265]: https://github.com/bytedance/deer-flow/pull/8265
[#8266]: https://github.com/bytedance/deer-flow/pull/8266
[#8267]: https://github.com/bytedance/deer-flow/pull/8267
[#8268]: https://github.com/bytedance/deer-flow/pull/8268
[#8269]: https://github.com/bytedance/deer-flow/pull/8269
[#8273]: https://github.com/bytedance/deer-flow/pull/8273
[#8277]: https://github.com/bytedance/deer-flow/pull/8277
[#8278]: https://github.com/bytedance/deer-flow/pull/8278
[#8279]: https://github.com/bytedance/deer-flow/pull/8279
[#8281]: https://github.com/bytedance/deer-flow/pull/8281
[#8285]: https://github.com/bytedance/deer-flow/pull/8285
[#8286]: https://github.com/bytedance/deer-flow/pull/8286
[#8287]: https://github.com/bytedance/deer-flow/pull/8287
[#8289]: https://github.com/bytedance/deer-flow/pull/8289
[#8293]: https://github.com/bytedance/deer-flow/pull/8293
[#8296]: https://github.com/bytedance/deer-flow/pull/8296
[#8299]: https://github.com/bytedance/deer-flow/pull/8299
[#8302]: https://github.com/bytedance/deer-flow/pull/8302
[#8305]: https://github.com/bytedance/deer-flow/pull/8305
[#8314]: https://github.com/bytedance/deer-flow/pull/8314
[#8315]: https://github.com/bytedance/deer-flow/pull/8315
[#8318]: https://github.com/bytedance/deer-flow/pull/8318
[#8319]: https://github.com/bytedance/deer-flow/pull/8319
[#8322]: https://github.com/bytedance/deer-flow/pull/8322
[#8323]: https://github.com/bytedance/deer-flow/pull/8323
[#8324]: https://github.com/bytedance/deer-flow/pull/8324
[#8325]: https://github.com/bytedance/deer-flow/pull/8325
[#8327]: https://github.com/bytedance/deer-flow/pull/8327
[#8330]: https://github.com/bytedance/deer-flow/pull/8330
[#8336]: https://github.com/bytedance/deer-flow/pull/8336
[#8337]: https://github.com/bytedance/deer-flow/pull/8337
[#8346]: https://github.com/bytedance/deer-flow/pull/8346
[#8347]: https://github.com/bytedance/deer-flow/pull/8347
[#8350]: https://github.com/bytedance/deer-flow/pull/8350
[#8354]: https://github.com/bytedance/deer-flow/pull/8354
[#8355]: https://github.com/bytedance/deer-flow/pull/8355
[#8356]: https://github.com/bytedance/deer-flow/pull/8356
[#8361]: https://github.com/bytedance/deer-flow/pull/8361
[#8362]: https://github.com/bytedance/deer-flow/pull/8362
[#8363]: https://github.com/bytedance/deer-flow/pull/8363
[#8370]: https://github.com/bytedance/deer-flow/pull/8370
[#8372]: https://github.com/bytedance/deer-flow/pull/8372
[#8374]: https://github.com/bytedance/deer-flow/pull/8374
[#8375]: https://github.com/bytedance/deer-flow/pull/8375
[#8378]: https://github.com/bytedance/deer-flow/pull/8378
[#8379]: https://github.com/bytedance/deer-flow/pull/8379
[#8384]: https://github.com/bytedance/deer-flow/pull/8384
[#8387]: https://github.com/bytedance/deer-flow/pull/8387
[#8390]: https://github.com/bytedance/deer-flow/pull/8390
[#8391]: https://github.com/bytedance/deer-flow/pull/8391
[#8393]: https://github.com/bytedance/deer-flow/pull/8393
[#8398]: https://github.com/bytedance/deer-flow/pull/8398
[#8402]: https://github.com/bytedance/deer-flow/pull/8402
[#8403]: https://github.com/bytedance/deer-flow/pull/8403
[#8408]: https://github.com/bytedance/deer-flow/pull/8408
[#8410]: https://github.com/bytedance/deer-flow/pull/8410
[#8411]: https://github.com/bytedance/deer-flow/pull/8411
[#8413]: https://github.com/bytedance/deer-flow/pull/8413
[#8414]: https://github.com/bytedance/deer-flow/pull/8414
[#8418]: https://github.com/bytedance/deer-flow/pull/8418
[#8422]: https://github.com/bytedance/deer-flow/pull/8422
[#8423]: https://github.com/bytedance/deer-flow/pull/8423
[#8424]: https://github.com/bytedance/deer-flow/pull/8424
[#8425]: https://github.com/bytedance/deer-flow/pull/8425
[#8427]: https://github.com/bytedance/deer-flow/pull/8427
[#8428]: https://github.com/bytedance/deer-flow/pull/8428
[#8429]: https://github.com/bytedance/deer-flow/pull/8429
[#8433]: https://github.com/bytedance/deer-flow/pull/8433
[#8435]: https://github.com/bytedance/deer-flow/pull/8435
[#8437]: https://github.com/bytedance/deer-flow/pull/8437
[#8439]: https://github.com/bytedance/deer-flow/pull/8439
[#8440]: https://github.com/bytedance/deer-flow/pull/8440
[#8444]: https://github.com/bytedance/deer-flow/pull/8444
[#8445]: https://github.com/bytedance/deer-flow/pull/8445
[#8446]: https://github.com/bytedance/deer-flow/pull/8446
[#8447]: https://github.com/bytedance/deer-flow/pull/8447
[#8449]: https://github.com/bytedance/deer-flow/pull/8449
[#8450]: https://github.com/bytedance/deer-flow/pull/8450
[#8451]: https://github.com/bytedance/deer-flow/pull/8451
[#8455]: https://github.com/bytedance/deer-flow/pull/8455
[#8457]: https://github.com/bytedance/deer-flow/pull/8457
[#8458]: https://github.com/bytedance/deer-flow/pull/8458
[#8460]: https://github.com/bytedance/deer-flow/pull/8460
[#8463]: https://github.com/bytedance/deer-flow/pull/8463
[#8464]: https://github.com/bytedance/deer-flow/pull/8464
[#8465]: https://github.com/bytedance/deer-flow/pull/8465
[#8469]: https://github.com/bytedance/deer-flow/pull/8469
[#8470]: https://github.com/bytedance/deer-flow/pull/8470
[#8472]: https://github.com/bytedance/deer-flow/pull/8472
[#8473]: https://github.com/bytedance/deer-flow/pull/8473
[#8474]: https://github.com/bytedance/deer-flow/pull/8474
[#8475]: https://github.com/bytedance/deer-flow/pull/8475
[#8476]: https://github.com/bytedance/deer-flow/pull/8476
[#8479]: https://github.com/bytedance/deer-flow/pull/8479
[#8480]: https://github.com/bytedance/deer-flow/pull/8480
[#8483]: https://github.com/bytedance/deer-flow/pull/8483
[#8485]: https://github.com/bytedance/deer-flow/pull/8485
[#8486]: https://github.com/bytedance/deer-flow/pull/8486
[#8487]: https://github.com/bytedance/deer-flow/pull/8487
[#8489]: https://github.com/bytedance/deer-flow/pull/8489
[#8493]: https://github.com/bytedance/deer-flow/pull/8493
[#8494]: https://github.com/bytedance/deer-flow/pull/8494
[#8505]: https://github.com/bytedance/deer-flow/pull/8505
[#8506]: https://github.com/bytedance/deer-flow/pull/8506
[#8507]: https://github.com/bytedance/deer-flow/pull/8507
[#8509]: https://github.com/bytedance/deer-flow/pull/8509
[#8511]: https://github.com/bytedance/deer-flow/pull/8511
[#8512]: https://github.com/bytedance/deer-flow/pull/8512
[#8513]: https://github.com/bytedance/deer-flow/pull/8513
[#8514]: https://github.com/bytedance/deer-flow/pull/8514
[#8515]: https://github.com/bytedance/deer-flow/pull/8515
[#8518]: https://github.com/bytedance/deer-flow/pull/8518
[#8520]: https://github.com/bytedance/deer-flow/pull/8520
[#8521]: https://github.com/bytedance/deer-flow/pull/8521
[#8522]: https://github.com/bytedance/deer-flow/pull/8522
[#8523]: https://github.com/bytedance/deer-flow/pull/8523
[#8524]: https://github.com/bytedance/deer-flow/pull/8524
[#8525]: https://github.com/bytedance/deer-flow/pull/8525
[#8529]: https://github.com/bytedance/deer-flow/pull/8529
[#8531]: https://github.com/bytedance/deer-flow/pull/8531
[#8537]: https://github.com/bytedance/deer-flow/pull/8537
[#8539]: https://github.com/bytedance/deer-flow/pull/8539
[#8540]: https://github.com/bytedance/deer-flow/pull/8540
[#8542]: https://github.com/bytedance/deer-flow/pull/8542
[#8544]: https://github.com/bytedance/deer-flow/pull/8544
[#8545]: https://github.com/bytedance/deer-flow/pull/8545
[#8553]: https://github.com/bytedance/deer-flow/pull/8553
[#8556]: https://github.com/bytedance/deer-flow/pull/8556
[#8557]: https://github.com/bytedance/deer-flow/pull/8557
[#8558]: https://github.com/bytedance/deer-flow/pull/8558
[#8561]: https://github.com/bytedance/deer-flow/pull/8561
[#8562]: https://github.com/bytedance/deer-flow/pull/8562
[#8564]: https://github.com/bytedance/deer-flow/pull/8564
[#8566]: https://github.com/bytedance/deer-flow/pull/8566
[#8567]: https://github.com/bytedance/deer-flow/pull/8567
[#8568]: https://github.com/bytedance/deer-flow/pull/8568
[#8574]: https://github.com/bytedance/deer-flow/pull/8574
[#8575]: https://github.com/bytedance/deer-flow/pull/8575
[#8576]: https://github.com/bytedance/deer-flow/pull/8576
[#8580]: https://github.com/bytedance/deer-flow/pull/8580
[#8588]: https://github.com/bytedance/deer-flow/pull/8588
[#8589]: https://github.com/bytedance/deer-flow/pull/8589
[#8590]: https://github.com/bytedance/deer-flow/pull/8590
[#8591]: https://github.com/bytedance/deer-flow/pull/8591
[#8593]: https://github.com/bytedance/deer-flow/pull/8593
[#8595]: https://github.com/bytedance/deer-flow/pull/8595
[#8597]: https://github.com/bytedance/deer-flow/pull/8597
[#8598]: https://github.com/bytedance/deer-flow/pull/8598
[#8600]: https://github.com/bytedance/deer-flow/pull/8600
[#8607]: https://github.com/bytedance/deer-flow/pull/8607
[#8608]: https://github.com/bytedance/deer-flow/pull/8608
[#8612]: https://github.com/bytedance/deer-flow/pull/8612
[#8614]: https://github.com/bytedance/deer-flow/pull/8614
[#8617]: https://github.com/bytedance/deer-flow/pull/8617
[#8620]: https://github.com/bytedance/deer-flow/pull/8620
[#8621]: https://github.com/bytedance/deer-flow/pull/8621
[#8623]: https://github.com/bytedance/deer-flow/pull/8623
[#8626]: https://github.com/bytedance/deer-flow/pull/8626
[#8627]: https://github.com/bytedance/deer-flow/pull/8627
[#8629]: https://github.com/bytedance/deer-flow/pull/8629
[#8630]: https://github.com/bytedance/deer-flow/pull/8630
[#8631]: https://github.com/bytedance/deer-flow/pull/8631
[#8633]: https://github.com/bytedance/deer-flow/pull/8633
[#8634]: https://github.com/bytedance/deer-flow/pull/8634
[#8638]: https://github.com/bytedance/deer-flow/pull/8638
[#8639]: https://github.com/bytedance/deer-flow/pull/8639
[#8644]: https://github.com/bytedance/deer-flow/pull/8644
[#8647]: https://github.com/bytedance/deer-flow/pull/8647
[#8648]: https://github.com/bytedance/deer-flow/pull/8648
[#8649]: https://github.com/bytedance/deer-flow/pull/8649
[#8651]: https://github.com/bytedance/deer-flow/pull/8651
[#8656]: https://github.com/bytedance/deer-flow/pull/8656
[#8659]: https://github.com/bytedance/deer-flow/pull/8659
[#8660]: https://github.com/bytedance/deer-flow/pull/8660
[#8662]: https://github.com/bytedance/deer-flow/pull/8662
[#8668]: https://github.com/bytedance/deer-flow/pull/8668
[#8670]: https://github.com/bytedance/deer-flow/pull/8670
[#8675]: https://github.com/bytedance/deer-flow/pull/8675
[#8678]: https://github.com/bytedance/deer-flow/pull/8678
[#8680]: https://github.com/bytedance/deer-flow/pull/8680
[#8682]: https://github.com/bytedance/deer-flow/pull/8682
[#8685]: https://github.com/bytedance/deer-flow/pull/8685
[#8688]: https://github.com/bytedance/deer-flow/pull/8688
[#8690]: https://github.com/bytedance/deer-flow/pull/8690
[#8692]: https://github.com/bytedance/deer-flow/pull/8692
[#8695]: https://github.com/bytedance/deer-flow/pull/8695
[#8697]: https://github.com/bytedance/deer-flow/pull/8697
[#8698]: https://github.com/bytedance/deer-flow/pull/8698
[#8700]: https://github.com/bytedance/deer-flow/pull/8700
[#8701]: https://github.com/bytedance/deer-flow/pull/8701
[#8703]: https://github.com/bytedance/deer-flow/pull/8703
[#8704]: https://github.com/bytedance/deer-flow/pull/8704
[#8708]: https://github.com/bytedance/deer-flow/pull/8708
[#8713]: https://github.com/bytedance/deer-flow/pull/8713
[#8714]: https://github.com/bytedance/deer-flow/pull/8714
[#8719]: https://github.com/bytedance/deer-flow/pull/8719
[#8720]: https://github.com/bytedance/deer-flow/pull/8720
[#8721]: https://github.com/bytedance/deer-flow/pull/8721
[#8728]: https://github.com/bytedance/deer-flow/pull/8728
[#8729]: https://github.com/bytedance/deer-flow/pull/8729
[#8731]: https://github.com/bytedance/deer-flow/pull/8731
[#8735]: https://github.com/bytedance/deer-flow/pull/8735
[#8736]: https://github.com/bytedance/deer-flow/pull/8736
[#8739]: https://github.com/bytedance/deer-flow/pull/8739
[#8742]: https://github.com/bytedance/deer-flow/pull/8742
[#8745]: https://github.com/bytedance/deer-flow/pull/8745
[#8746]: https://github.com/bytedance/deer-flow/pull/8746
[#8748]: https://github.com/bytedance/deer-flow/pull/8748
[#8751]: https://github.com/bytedance/deer-flow/pull/8751
[#8752]: https://github.com/bytedance/deer-flow/pull/8752
[#8755]: https://github.com/bytedance/deer-flow/pull/8755
[#8757]: https://github.com/bytedance/deer-flow/pull/8757
[#8758]: https://github.com/bytedance/deer-flow/pull/8758
[#8760]: https://github.com/bytedance/deer-flow/pull/8760
[#8761]: https://github.com/bytedance/deer-flow/pull/8761
[#8762]: https://github.com/bytedance/deer-flow/pull/8762
[#8763]: https://github.com/bytedance/deer-flow/pull/8763
[#8765]: https://github.com/bytedance/deer-flow/pull/8765
[#8766]: https://github.com/bytedance/deer-flow/pull/8766
[#8770]: https://github.com/bytedance/deer-flow/pull/8770
[#8771]: https://github.com/bytedance/deer-flow/pull/8771
[#8772]: https://github.com/bytedance/deer-flow/pull/8772
[#8777]: https://github.com/bytedance/deer-flow/pull/8777
[#8779]: https://github.com/bytedance/deer-flow/pull/8779
[#8781]: https://github.com/bytedance/deer-flow/pull/8781
[#8784]: https://github.com/bytedance/deer-flow/pull/8784
[#8785]: https://github.com/bytedance/deer-flow/pull/8785
[#8787]: https://github.com/bytedance/deer-flow/pull/8787
[#8788]: https://github.com/bytedance/deer-flow/pull/8788
[#8790]: https://github.com/bytedance/deer-flow/pull/8790
[#8792]: https://github.com/bytedance/deer-flow/pull/8792
[#8793]: https://github.com/bytedance/deer-flow/pull/8793
[#8796]: https://github.com/bytedance/deer-flow/pull/8796
[#8798]: https://github.com/bytedance/deer-flow/pull/8798
[#8799]: https://github.com/bytedance/deer-flow/pull/8799
[#8801]: https://github.com/bytedance/deer-flow/pull/8801
[#8802]: https://github.com/bytedance/deer-flow/pull/8802
[#8807]: https://github.com/bytedance/deer-flow/pull/8807
[#8811]: https://github.com/bytedance/deer-flow/pull/8811
[#8813]: https://github.com/bytedance/deer-flow/pull/8813
[#8817]: https://github.com/bytedance/deer-flow/pull/8817
[#8822]: https://github.com/bytedance/deer-flow/pull/8822
[#8827]: https://github.com/bytedance/deer-flow/pull/8827
[#8829]: https://github.com/bytedance/deer-flow/pull/8829
[#8831]: https://github.com/bytedance/deer-flow/pull/8831
[#8834]: https://github.com/bytedance/deer-flow/pull/8834
[#8839]: https://github.com/bytedance/deer-flow/pull/8839
[#8843]: https://github.com/bytedance/deer-flow/pull/8843
[#8847]: https://github.com/bytedance/deer-flow/pull/8847
[#8849]: https://github.com/bytedance/deer-flow/pull/8849
[#8854]: https://github.com/bytedance/deer-flow/pull/8854
[#8862]: https://github.com/bytedance/deer-flow/pull/8862
[#8863]: https://github.com/bytedance/deer-flow/pull/8863
[#8864]: https://github.com/bytedance/deer-flow/pull/8864
[#8867]: https://github.com/bytedance/deer-flow/pull/8867
[#8870]: https://github.com/bytedance/deer-flow/pull/8870
[#8873]: https://github.com/bytedance/deer-flow/pull/8873
[#8879]: https://github.com/bytedance/deer-flow/pull/8879
[#8884]: https://github.com/bytedance/deer-flow/pull/8884
[#8885]: https://github.com/bytedance/deer-flow/pull/8885
[#8886]: https://github.com/bytedance/deer-flow/pull/8886
[#8890]: https://github.com/bytedance/deer-flow/pull/8890
[#8892]: https://github.com/bytedance/deer-flow/pull/8892
[#8897]: https://github.com/bytedance/deer-flow/pull/8897
[#8898]: https://github.com/bytedance/deer-flow/pull/8898
[#8902]: https://github.com/bytedance/deer-flow/pull/8902
[#8903]: https://github.com/bytedance/deer-flow/pull/8903
[#8905]: https://github.com/bytedance/deer-flow/pull/8905
[#8907]: https://github.com/bytedance/deer-flow/pull/8907
[#8913]: https://github.com/bytedance/deer-flow/pull/8913
[#8924]: https://github.com/bytedance/deer-flow/pull/8924
[#8925]: https://github.com/bytedance/deer-flow/pull/8925
[#8928]: https://github.com/bytedance/deer-flow/pull/8928
[#8931]: https://github.com/bytedance/deer-flow/pull/8931
[#8934]: https://github.com/bytedance/deer-flow/pull/8934
[#8935]: https://github.com/bytedance/deer-flow/pull/8935
[#8936]: https://github.com/bytedance/deer-flow/pull/8936
[#8938]: https://github.com/bytedance/deer-flow/pull/8938
[#8942]: https://github.com/bytedance/deer-flow/pull/8942
[#8946]: https://github.com/bytedance/deer-flow/pull/8946
[#8950]: https://github.com/bytedance/deer-flow/pull/8950
[#8953]: https://github.com/bytedance/deer-flow/pull/8953
[#8954]: https://github.com/bytedance/deer-flow/pull/8954
[#8955]: https://github.com/bytedance/deer-flow/pull/8955
[#8957]: https://github.com/bytedance/deer-flow/pull/8957
[#8958]: https://github.com/bytedance/deer-flow/pull/8958
[#8959]: https://github.com/bytedance/deer-flow/pull/8959
[#8964]: https://github.com/bytedance/deer-flow/pull/8964
[#8965]: https://github.com/bytedance/deer-flow/pull/8965
[#8966]: https://github.com/bytedance/deer-flow/pull/8966
[#8968]: https://github.com/bytedance/deer-flow/pull/8968
[#8970]: https://github.com/bytedance/deer-flow/pull/8970
[#8974]: https://github.com/bytedance/deer-flow/pull/8974
[#8976]: https://github.com/bytedance/deer-flow/pull/8976
[#8978]: https://github.com/bytedance/deer-flow/pull/8978
[#8981]: https://github.com/bytedance/deer-flow/pull/8981
[#8984]: https://github.com/bytedance/deer-flow/pull/8984
[#8986]: https://github.com/bytedance/deer-flow/pull/8986
[#8991]: https://github.com/bytedance/deer-flow/pull/8991
[#8992]: https://github.com/bytedance/deer-flow/pull/8992
[#8993]: https://github.com/bytedance/deer-flow/pull/8993
[#8996]: https://github.com/bytedance/deer-flow/pull/8996
[#8999]: https://github.com/bytedance/deer-flow/pull/8999
[#9002]: https://github.com/bytedance/deer-flow/pull/9002
[#9009]: https://github.com/bytedance/deer-flow/pull/9009
[#9011]: https://github.com/bytedance/deer-flow/pull/9011
[#9015]: https://github.com/bytedance/deer-flow/pull/9015
[#9016]: https://github.com/bytedance/deer-flow/pull/9016
[#9020]: https://github.com/bytedance/deer-flow/pull/9020
[#9021]: https://github.com/bytedance/deer-flow/pull/9021
[#9022]: https://github.com/bytedance/deer-flow/pull/9022
[#9023]: https://github.com/bytedance/deer-flow/pull/9023
[#9026]: https://github.com/bytedance/deer-flow/pull/9026
[#9028]: https://github.com/bytedance/deer-flow/pull/9028
[#9029]: https://github.com/bytedance/deer-flow/pull/9029
[#9030]: https://github.com/bytedance/deer-flow/pull/9030
[#9032]: https://github.com/bytedance/deer-flow/pull/9032
[#9033]: https://github.com/bytedance/deer-flow/pull/9033
[#9034]: https://github.com/bytedance/deer-flow/pull/9034
[#9039]: https://github.com/bytedance/deer-flow/pull/9039
[#9041]: https://github.com/bytedance/deer-flow/pull/9041
[#9045]: https://github.com/bytedance/deer-flow/pull/9045
[#9046]: https://github.com/bytedance/deer-flow/pull/9046
[#9048]: https://github.com/bytedance/deer-flow/pull/9048
[#9053]: https://github.com/bytedance/deer-flow/pull/9053
[#9060]: https://github.com/bytedance/deer-flow/pull/9060
[#9063]: https://github.com/bytedance/deer-flow/pull/9063
[#9064]: https://github.com/bytedance/deer-flow/pull/9064
[#9065]: https://github.com/bytedance/deer-flow/pull/9065
[#9073]: https://github.com/bytedance/deer-flow/pull/9073
[#9074]: https://github.com/bytedance/deer-flow/pull/9074
[#9076]: https://github.com/bytedance/deer-flow/pull/9076
[#9077]: https://github.com/bytedance/deer-flow/pull/9077
[#9081]: https://github.com/bytedance/deer-flow/pull/9081
[#9083]: https://github.com/bytedance/deer-flow/pull/9083
[#9084]: https://github.com/bytedance/deer-flow/pull/9084
[#9085]: https://github.com/bytedance/deer-flow/pull/9085
[#9087]: https://github.com/bytedance/deer-flow/pull/9087
[#9088]: https://github.com/bytedance/deer-flow/pull/9088
[#9090]: https://github.com/bytedance/deer-flow/pull/9090
[#9093]: https://github.com/bytedance/deer-flow/pull/9093
[#9094]: https://github.com/bytedance/deer-flow/pull/9094
[#9095]: https://github.com/bytedance/deer-flow/pull/9095
[#9098]: https://github.com/bytedance/deer-flow/pull/9098
[#9099]: https://github.com/bytedance/deer-flow/issues/9099
[#9102]: https://github.com/bytedance/deer-flow/pull/9102
[#9103]: https://github.com/bytedance/deer-flow/pull/9103
[#9105]: https://github.com/bytedance/deer-flow/pull/9105
[#9106]: https://github.com/bytedance/deer-flow/pull/9106
[#9109]: https://github.com/bytedance/deer-flow/pull/9109
[#9114]: https://github.com/bytedance/deer-flow/pull/9114
[#9117]: https://github.com/bytedance/deer-flow/pull/9117
[#9120]: https://github.com/bytedance/deer-flow/pull/9120
[#9123]: https://github.com/bytedance/deer-flow/pull/9123
[#9135]: https://github.com/bytedance/deer-flow/pull/9135
[#9139]: https://github.com/bytedance/deer-flow/pull/9139
[#9146]: https://github.com/bytedance/deer-flow/pull/9146
[#9147]: https://github.com/bytedance/deer-flow/pull/9147
[#9150]: https://github.com/bytedance/deer-flow/pull/9150
[#9152]: https://github.com/bytedance/deer-flow/pull/9152
[#9154]: https://github.com/bytedance/deer-flow/pull/9154
[#9156]: https://github.com/bytedance/deer-flow/pull/9156
[#9157]: https://github.com/bytedance/deer-flow/pull/9157
[#9159]: https://github.com/bytedance/deer-flow/pull/9159
[#9160]: https://github.com/bytedance/deer-flow/pull/9160
[#9162]: https://github.com/bytedance/deer-flow/pull/9162
[#9166]: https://github.com/bytedance/deer-flow/pull/9166
[#9167]: https://github.com/bytedance/deer-flow/pull/9167
[#9168]: https://github.com/bytedance/deer-flow/pull/9168
[#9169]: https://github.com/bytedance/deer-flow/pull/9169
[#9171]: https://github.com/bytedance/deer-flow/pull/9171
[#9172]: https://github.com/bytedance/deer-flow/pull/9172
[#9174]: https://github.com/bytedance/deer-flow/pull/9174
[#9175]: https://github.com/bytedance/deer-flow/pull/9175
[#9177]: https://github.com/bytedance/deer-flow/pull/9177
[#9178]: https://github.com/bytedance/deer-flow/pull/9178
[#9181]: https://github.com/bytedance/deer-flow/pull/9181
[#9184]: https://github.com/bytedance/deer-flow/pull/9184
[#9185]: https://github.com/bytedance/deer-flow/pull/9185
[#9186]: https://github.com/bytedance/deer-flow/pull/9186
[#9190]: https://github.com/bytedance/deer-flow/pull/9190
[#9191]: https://github.com/bytedance/deer-flow/pull/9191
[#9194]: https://github.com/bytedance/deer-flow/pull/9194
[#9195]: https://github.com/bytedance/deer-flow/pull/9195
[#9196]: https://github.com/bytedance/deer-flow/pull/9196
[#9197]: https://github.com/bytedance/deer-flow/pull/9197
[#9199]: https://github.com/bytedance/deer-flow/pull/9199
[#9201]: https://github.com/bytedance/deer-flow/pull/9201
[#9202]: https://github.com/bytedance/deer-flow/pull/9202
[#9203]: https://github.com/bytedance/deer-flow/pull/9203
[#9204]: https://github.com/bytedance/deer-flow/pull/9204
[#9207]: https://github.com/bytedance/deer-flow/pull/9207
[#9208]: https://github.com/bytedance/deer-flow/pull/9208
[#9213]: https://github.com/bytedance/deer-flow/pull/9213
[#9214]: https://github.com/bytedance/deer-flow/pull/9214
[#9215]: https://github.com/bytedance/deer-flow/pull/9215
[#9216]: https://github.com/bytedance/deer-flow/pull/9216
[#9218]: https://github.com/bytedance/deer-flow/pull/9218
[#9219]: https://github.com/bytedance/deer-flow/pull/9219
[#9221]: https://github.com/bytedance/deer-flow/pull/9221
[#9223]: https://github.com/bytedance/deer-flow/pull/9223
[#9224]: https://github.com/bytedance/deer-flow/pull/9224
[#9225]: https://github.com/bytedance/deer-flow/pull/9225
[#9227]: https://github.com/bytedance/deer-flow/pull/9227
[#9235]: https://github.com/bytedance/deer-flow/pull/9235
[#9236]: https://github.com/bytedance/deer-flow/pull/9236
[#9237]: https://github.com/bytedance/deer-flow/pull/9237
[#9241]: https://github.com/bytedance/deer-flow/pull/9241
[#9242]: https://github.com/bytedance/deer-flow/pull/9242
[#9245]: https://github.com/bytedance/deer-flow/pull/9245
[#9246]: https://github.com/bytedance/deer-flow/pull/9246
[#9252]: https://github.com/bytedance/deer-flow/pull/9252
[#9254]: https://github.com/bytedance/deer-flow/pull/9254
[#9255]: https://github.com/bytedance/deer-flow/pull/9255
[#9256]: https://github.com/bytedance/deer-flow/pull/9256
[#9258]: https://github.com/bytedance/deer-flow/pull/9258
[#9260]: https://github.com/bytedance/deer-flow/pull/9260
[#9261]: https://github.com/bytedance/deer-flow/pull/9261
[#9262]: https://github.com/bytedance/deer-flow/pull/9262
[#9263]: https://github.com/bytedance/deer-flow/pull/9263
[#9264]: https://github.com/bytedance/deer-flow/pull/9264
[#9272]: https://github.com/bytedance/deer-flow/pull/9272
[#9273]: https://github.com/bytedance/deer-flow/pull/9273
[#9280]: https://github.com/bytedance/deer-flow/pull/9280
[#9286]: https://github.com/bytedance/deer-flow/pull/9286
[#9287]: https://github.com/bytedance/deer-flow/pull/9287
[#9292]: https://github.com/bytedance/deer-flow/pull/9292
[#9293]: https://github.com/bytedance/deer-flow/pull/9293
[#9298]: https://github.com/bytedance/deer-flow/pull/9298
[#9299]: https://github.com/bytedance/deer-flow/pull/9299
[#9301]: https://github.com/bytedance/deer-flow/pull/9301
[#9304]: https://github.com/bytedance/deer-flow/pull/9304
[#9305]: https://github.com/bytedance/deer-flow/pull/9305
[#9306]: https://github.com/bytedance/deer-flow/pull/9306
[#9310]: https://github.com/bytedance/deer-flow/pull/9310
[#9313]: https://github.com/bytedance/deer-flow/pull/9313
[#9314]: https://github.com/bytedance/deer-flow/pull/9314
[#9322]: https://github.com/bytedance/deer-flow/pull/9322
[#9327]: https://github.com/bytedance/deer-flow/pull/9327
[#9329]: https://github.com/bytedance/deer-flow/pull/9329
[#9335]: https://github.com/bytedance/deer-flow/pull/9335
[#9337]: https://github.com/bytedance/deer-flow/pull/9337
[#9340]: https://github.com/bytedance/deer-flow/pull/9340
[#9343]: https://github.com/bytedance/deer-flow/pull/9343
[#9344]: https://github.com/bytedance/deer-flow/pull/9344
[#9346]: https://github.com/bytedance/deer-flow/pull/9346
[#9348]: https://github.com/bytedance/deer-flow/pull/9348
[#9358]: https://github.com/bytedance/deer-flow/pull/9358
[#9360]: https://github.com/bytedance/deer-flow/pull/9360
[#9364]: https://github.com/bytedance/deer-flow/pull/9364
[#9368]: https://github.com/bytedance/deer-flow/pull/9368
[#9369]: https://github.com/bytedance/deer-flow/pull/9369
[#9371]: https://github.com/bytedance/deer-flow/pull/9371
[#9374]: https://github.com/bytedance/deer-flow/pull/9374
[#9375]: https://github.com/bytedance/deer-flow/pull/9375
[#9379]: https://github.com/bytedance/deer-flow/pull/9379
[#9382]: https://github.com/bytedance/deer-flow/pull/9382
[#9385]: https://github.com/bytedance/deer-flow/pull/9385
[#9389]: https://github.com/bytedance/deer-flow/pull/9389
[#9390]: https://github.com/bytedance/deer-flow/pull/9390
[#9391]: https://github.com/bytedance/deer-flow/pull/9391
[#9400]: https://github.com/bytedance/deer-flow/pull/9400
[#9402]: https://github.com/bytedance/deer-flow/pull/9402
[#9404]: https://github.com/bytedance/deer-flow/pull/9404
[#9405]: https://github.com/bytedance/deer-flow/pull/9405
[#9408]: https://github.com/bytedance/deer-flow/pull/9408
[#9409]: https://github.com/bytedance/deer-flow/pull/9409
[#9410]: https://github.com/bytedance/deer-flow/pull/9410
[#9412]: https://github.com/bytedance/deer-flow/pull/9412
[#9413]: https://github.com/bytedance/deer-flow/pull/9413
[#9414]: https://github.com/bytedance/deer-flow/pull/9414
[#9415]: https://github.com/bytedance/deer-flow/pull/9415
[#9426]: https://github.com/bytedance/deer-flow/pull/9426
[#9427]: https://github.com/bytedance/deer-flow/pull/9427
[#9429]: https://github.com/bytedance/deer-flow/pull/9429
[#9437]: https://github.com/bytedance/deer-flow/pull/9437
[#9438]: https://github.com/bytedance/deer-flow/pull/9438
[#9441]: https://github.com/bytedance/deer-flow/pull/9441
[#9442]: https://github.com/bytedance/deer-flow/pull/9442
[#9443]: https://github.com/bytedance/deer-flow/pull/9443
[#9445]: https://github.com/bytedance/deer-flow/pull/9445
[#9449]: https://github.com/bytedance/deer-flow/pull/9449
[#9453]: https://github.com/bytedance/deer-flow/pull/9453
[#9454]: https://github.com/bytedance/deer-flow/pull/9454
[#9458]: https://github.com/bytedance/deer-flow/pull/9458
[#9460]: https://github.com/bytedance/deer-flow/pull/9460
[#9465]: https://github.com/bytedance/deer-flow/pull/9465
[#9466]: https://github.com/bytedance/deer-flow/pull/9466
[#9467]: https://github.com/bytedance/deer-flow/pull/9467
[#9470]: https://github.com/bytedance/deer-flow/pull/9470
[#9471]: https://github.com/bytedance/deer-flow/pull/9471
[#9473]: https://github.com/bytedance/deer-flow/pull/9473
[#9485]: https://github.com/bytedance/deer-flow/pull/9485
[#9486]: https://github.com/bytedance/deer-flow/pull/9486
[#9489]: https://github.com/bytedance/deer-flow/pull/9489
[#9490]: https://github.com/bytedance/deer-flow/pull/9490
[#9492]: https://github.com/bytedance/deer-flow/pull/9492
[#9493]: https://github.com/bytedance/deer-flow/pull/9493
[#9494]: https://github.com/bytedance/deer-flow/pull/9494
[#9497]: https://github.com/bytedance/deer-flow/pull/9497
[#9498]: https://github.com/bytedance/deer-flow/pull/9498
[#9501]: https://github.com/bytedance/deer-flow/pull/9501
[#9502]: https://github.com/bytedance/deer-flow/pull/9502
[#9503]: https://github.com/bytedance/deer-flow/pull/9503
[#9505]: https://github.com/bytedance/deer-flow/pull/9505
[#9506]: https://github.com/bytedance/deer-flow/pull/9506
[#9513]: https://github.com/bytedance/deer-flow/pull/9513
[#9518]: https://github.com/bytedance/deer-flow/pull/9518
[#9519]: https://github.com/bytedance/deer-flow/pull/9519
[#9523]: https://github.com/bytedance/deer-flow/pull/9523
[#9527]: https://github.com/bytedance/deer-flow/pull/9527
[#9529]: https://github.com/bytedance/deer-flow/pull/9529
[#9532]: https://github.com/bytedance/deer-flow/pull/9532
[#9535]: https://github.com/bytedance/deer-flow/pull/9535
[#9541]: https://github.com/bytedance/deer-flow/pull/9541
[#9543]: https://github.com/bytedance/deer-flow/pull/9543
[#9544]: https://github.com/bytedance/deer-flow/pull/9544
[#9546]: https://github.com/bytedance/deer-flow/pull/9546
[#9552]: https://github.com/bytedance/deer-flow/pull/9552
[#9556]: https://github.com/bytedance/deer-flow/pull/9556
[#9557]: https://github.com/bytedance/deer-flow/pull/9557
[#9559]: https://github.com/bytedance/deer-flow/pull/9559
[#9562]: https://github.com/bytedance/deer-flow/pull/9562
[#9563]: https://github.com/bytedance/deer-flow/pull/9563
[#9565]: https://github.com/bytedance/deer-flow/pull/9565
[#9566]: https://github.com/bytedance/deer-flow/pull/9566
[#9568]: https://github.com/bytedance/deer-flow/pull/9568
[#9569]: https://github.com/bytedance/deer-flow/pull/9569
[#9570]: https://github.com/bytedance/deer-flow/pull/9570
[#9572]: https://github.com/bytedance/deer-flow/pull/9572
[#9573]: https://github.com/bytedance/deer-flow/pull/9573
[#9575]: https://github.com/bytedance/deer-flow/pull/9575
[#9577]: https://github.com/bytedance/deer-flow/pull/9577
[#9581]: https://github.com/bytedance/deer-flow/pull/9581
[#9582]: https://github.com/bytedance/deer-flow/pull/9582
[#9583]: https://github.com/bytedance/deer-flow/pull/9583
[#9585]: https://github.com/bytedance/deer-flow/pull/9585
[#9587]: https://github.com/bytedance/deer-flow/pull/9587
[#9589]: https://github.com/bytedance/deer-flow/pull/9589
[#9591]: https://github.com/bytedance/deer-flow/pull/9591
[#9592]: https://github.com/bytedance/deer-flow/pull/9592
[#9594]: https://github.com/bytedance/deer-flow/pull/9594
[#9599]: https://github.com/bytedance/deer-flow/pull/9599
[#9602]: https://github.com/bytedance/deer-flow/pull/9602
[#9603]: https://github.com/bytedance/deer-flow/pull/9603
[#9607]: https://github.com/bytedance/deer-flow/pull/9607
[#9608]: https://github.com/bytedance/deer-flow/pull/9608
[#9610]: https://github.com/bytedance/deer-flow/pull/9610
[#9612]: https://github.com/bytedance/deer-flow/pull/9612
[#9613]: https://github.com/bytedance/deer-flow/pull/9613
[#9615]: https://github.com/bytedance/deer-flow/pull/9615
[#9616]: https://github.com/bytedance/deer-flow/pull/9616
[#9619]: https://github.com/bytedance/deer-flow/pull/9619
[#9628]: https://github.com/bytedance/deer-flow/pull/9628
[#9633]: https://github.com/bytedance/deer-flow/pull/9633
[#9636]: https://github.com/bytedance/deer-flow/pull/9636
[#9638]: https://github.com/bytedance/deer-flow/pull/9638
[#9641]: https://github.com/bytedance/deer-flow/pull/9641
[#9642]: https://github.com/bytedance/deer-flow/pull/9642
[#9643]: https://github.com/bytedance/deer-flow/pull/9643
[#9644]: https://github.com/bytedance/deer-flow/pull/9644
[#9647]: https://github.com/bytedance/deer-flow/pull/9647
[#9648]: https://github.com/bytedance/deer-flow/pull/9648
[#9655]: https://github.com/bytedance/deer-flow/pull/9655
[#9656]: https://github.com/bytedance/deer-flow/pull/9656
[#9659]: https://github.com/bytedance/deer-flow/pull/9659
[#9661]: https://github.com/bytedance/deer-flow/pull/9661
[#9663]: https://github.com/bytedance/deer-flow/pull/9663
[#9666]: https://github.com/bytedance/deer-flow/pull/9666
[#9670]: https://github.com/bytedance/deer-flow/pull/9670
[#9671]: https://github.com/bytedance/deer-flow/pull/9671
[#9677]: https://github.com/bytedance/deer-flow/pull/9677
[#9679]: https://github.com/bytedance/deer-flow/pull/9679
[#9680]: https://github.com/bytedance/deer-flow/pull/9680
[#9684]: https://github.com/bytedance/deer-flow/pull/9684
[#9685]: https://github.com/bytedance/deer-flow/pull/9685
[#9687]: https://github.com/bytedance/deer-flow/pull/9687
[#9692]: https://github.com/bytedance/deer-flow/pull/9692
[#9693]: https://github.com/bytedance/deer-flow/pull/9693
[#9701]: https://github.com/bytedance/deer-flow/pull/9701
[#9704]: https://github.com/bytedance/deer-flow/pull/9704
[#9705]: https://github.com/bytedance/deer-flow/pull/9705
[#9714]: https://github.com/bytedance/deer-flow/pull/9714
[#9717]: https://github.com/bytedance/deer-flow/pull/9717
[#9722]: https://github.com/bytedance/deer-flow/pull/9722
[#9723]: https://github.com/bytedance/deer-flow/pull/9723
[#9724]: https://github.com/bytedance/deer-flow/pull/9724
[#9726]: https://github.com/bytedance/deer-flow/pull/9726
[#9727]: https://github.com/bytedance/deer-flow/pull/9727
[#9731]: https://github.com/bytedance/deer-flow/pull/9731
[#9735]: https://github.com/bytedance/deer-flow/pull/9735
[#9737]: https://github.com/bytedance/deer-flow/pull/9737
[#9740]: https://github.com/bytedance/deer-flow/pull/9740
[#9741]: https://github.com/bytedance/deer-flow/pull/9741
[#9743]: https://github.com/bytedance/deer-flow/pull/9743
[#9749]: https://github.com/bytedance/deer-flow/pull/9749
[#9759]: https://github.com/bytedance/deer-flow/pull/9759
[#9761]: https://github.com/bytedance/deer-flow/pull/9761
[#9766]: https://github.com/bytedance/deer-flow/pull/9766
[#9768]: https://github.com/bytedance/deer-flow/pull/9768
[#9769]: https://github.com/bytedance/deer-flow/pull/9769
[#9772]: https://github.com/bytedance/deer-flow/pull/9772
[#9775]: https://github.com/bytedance/deer-flow/pull/9775
[#9776]: https://github.com/bytedance/deer-flow/pull/9776
[#9777]: https://github.com/bytedance/deer-flow/pull/9777
[#9781]: https://github.com/bytedance/deer-flow/pull/9781
[#9782]: https://github.com/bytedance/deer-flow/pull/9782
[#9783]: https://github.com/bytedance/deer-flow/pull/9783
[#9784]: https://github.com/bytedance/deer-flow/pull/9784
[#9787]: https://github.com/bytedance/deer-flow/pull/9787
[#9790]: https://github.com/bytedance/deer-flow/pull/9790
[#9791]: https://github.com/bytedance/deer-flow/pull/9791
[#9794]: https://github.com/bytedance/deer-flow/pull/9794
[#9801]: https://github.com/bytedance/deer-flow/pull/9801
[#9802]: https://github.com/bytedance/deer-flow/pull/9802
[#9804]: https://github.com/bytedance/deer-flow/pull/9804
[#9813]: https://github.com/bytedance/deer-flow/pull/9813
[#9814]: https://github.com/bytedance/deer-flow/pull/9814
[#9816]: https://github.com/bytedance/deer-flow/pull/9816
[#9822]: https://github.com/bytedance/deer-flow/pull/9822
[#9824]: https://github.com/bytedance/deer-flow/pull/9824
[#9825]: https://github.com/bytedance/deer-flow/pull/9825
[#9826]: https://github.com/bytedance/deer-flow/pull/9826
[#9827]: https://github.com/bytedance/deer-flow/pull/9827
[#9832]: https://github.com/bytedance/deer-flow/pull/9832
[#9833]: https://github.com/bytedance/deer-flow/pull/9833
[#9834]: https://github.com/bytedance/deer-flow/pull/9834
[#9847]: https://github.com/bytedance/deer-flow/pull/9847
[#9848]: https://github.com/bytedance/deer-flow/pull/9848
[#9852]: https://github.com/bytedance/deer-flow/pull/9852
[#9858]: https://github.com/bytedance/deer-flow/pull/9858
[#9860]: https://github.com/bytedance/deer-flow/pull/9860
[#9861]: https://github.com/bytedance/deer-flow/pull/9861
[#9865]: https://github.com/bytedance/deer-flow/pull/9865
[#9866]: https://github.com/bytedance/deer-flow/pull/9866
[#9871]: https://github.com/bytedance/deer-flow/pull/9871
[#9872]: https://github.com/bytedance/deer-flow/pull/9872
[#9873]: https://github.com/bytedance/deer-flow/pull/9873
[#9877]: https://github.com/bytedance/deer-flow/pull/9877
[#9883]: https://github.com/bytedance/deer-flow/pull/9883
[#9884]: https://github.com/bytedance/deer-flow/pull/9884
[#9886]: https://github.com/bytedance/deer-flow/pull/9886
[#9889]: https://github.com/bytedance/deer-flow/pull/9889
[#9895]: https://github.com/bytedance/deer-flow/pull/9895
[#9899]: https://github.com/bytedance/deer-flow/pull/9899
[#9903]: https://github.com/bytedance/deer-flow/pull/9903
[#9905]: https://github.com/bytedance/deer-flow/pull/9905
[#9906]: https://github.com/bytedance/deer-flow/pull/9906
[#9917]: https://github.com/bytedance/deer-flow/pull/9917
[#9926]: https://github.com/bytedance/deer-flow/pull/9926
[#9930]: https://github.com/bytedance/deer-flow/pull/9930
[#9932]: https://github.com/bytedance/deer-flow/pull/9932
[#9936]: https://github.com/bytedance/deer-flow/pull/9936
[#9938]: https://github.com/bytedance/deer-flow/pull/9938
[#9941]: https://github.com/bytedance/deer-flow/pull/9941
[#9948]: https://github.com/bytedance/deer-flow/pull/9948
[#9949]: https://github.com/bytedance/deer-flow/pull/9949
[#9961]: https://github.com/bytedance/deer-flow/pull/9961
[#9964]: https://github.com/bytedance/deer-flow/pull/9964
[#9967]: https://github.com/bytedance/deer-flow/pull/9967
[#9970]: https://github.com/bytedance/deer-flow/pull/9970
[#9971]: https://github.com/bytedance/deer-flow/pull/9971
[#9976]: https://github.com/bytedance/deer-flow/pull/9976
[#9981]: https://github.com/bytedance/deer-flow/pull/9981
[#9987]: https://github.com/bytedance/deer-flow/pull/9987
[#9989]: https://github.com/bytedance/deer-flow/pull/9989
[#9992]: https://github.com/bytedance/deer-flow/pull/9992
[#9995]: https://github.com/bytedance/deer-flow/pull/9995
[#9998]: https://github.com/bytedance/deer-flow/pull/9998
[#10005]: https://github.com/bytedance/deer-flow/pull/10005
[#10021]: https://github.com/bytedance/deer-flow/pull/10021
[#10024]: https://github.com/bytedance/deer-flow/pull/10024
[#10025]: https://github.com/bytedance/deer-flow/pull/10025
[#10026]: https://github.com/bytedance/deer-flow/pull/10026
[#10032]: https://github.com/bytedance/deer-flow/pull/10032
[#10034]: https://github.com/bytedance/deer-flow/pull/10034
[#10044]: https://github.com/bytedance/deer-flow/pull/10044
[#10047]: https://github.com/bytedance/deer-flow/pull/10047
[#10048]: https://github.com/bytedance/deer-flow/pull/10048
[#10050]: https://github.com/bytedance/deer-flow/pull/10050
[#10051]: https://github.com/bytedance/deer-flow/pull/10051
[#10070]: https://github.com/bytedance/deer-flow/pull/10070
[#10113]: https://github.com/bytedance/deer-flow/pull/10113
[#10114]: https://github.com/bytedance/deer-flow/pull/10114
[#10134]: https://github.com/bytedance/deer-flow/pull/10134