# 跨 Sandbox Provider 的故障恢复方案

评审草案 · 2026-12-01 · 基于 DeerFlow `upstream/main` 的 `5c3899a6f`。

2026-12-02 确定首期范围为公共租约契约与 AIO。其余七个 provider 继承明确抛出 `NotImplementedError` 的新接口。框架通过 `supports_instance_recovery` 选择调用路径。已声明支持的实现若内部抛出异常，应保留该故障，避免再走旧路径重复申请沙箱。

**建议沿用现有 provider 工厂，在 harness 增加可选的实例失效通知。Provider 发现某个沙箱实例失效时，能让本进程的调用方停止复用该实例。下一次真正需要沙箱的操作按原用户和线程重新获取。** 恢复可用环境、找回文件和继续执行一条被中断的命令，是三个不同的承诺。本方案统一第一个。文件取决于各家的挂载、同步或快照，已提交的操作保留原结果或报告结果未知。

## 1. 一个故障怎样走完

假设线程正在执行一个生成报表的命令。容器中途退出，但 Gateway 内存里还留着客户端。当前 `SandboxLeaseManager` 的快速路径只要能按 ID 找到对象，就可能继续交出旧客户端。单改 `acquire()` 的探活逻辑，覆盖不到这个路径。在 `get()` 里直接访问 Docker 或云 API 又会阻塞异步工具调用，因为 `get()` 和 `get_scoped()` 约定只查进程内存。[租约快速路径](../../../backend/packages/harness/deerflow/sandbox/lease.py) · [沙箱调用约定](../../../backend/packages/harness/deerflow/sandbox/AGENTS.md)

按本提案，调用方会看到下面的行为。

1. 命令断线时，本次工具返回已有的部分输出和可确定的状态。如果只知道请求已经发出，就报告“命令结果未知，未自动重试”。命令可能已经写完报表或触发了后续动作，仅凭断线就重发会产生重复副作用。
2. Provider 根据 SDK 事件或后续探测判断原因。确认原容器退出后，立即让旧客户端对新的获取不可见。只有连接异常时，先保留远端资源，标记该客户端需要复核。
3. 下一次工具确实需要沙箱时，重新校验授权与作用域。Provider 在原作用域内重连、恢复或创建实例，完成就绪检查及该后端要求的文件和技能准备后，再交付客户端。用户可能拿到相同的逻辑沙箱 ID。
4. 如果必须创建全新的运行环境，能接续的进度取决于哪些数据已经持久化。例如本地 Docker 挂载目录中已经写完的报表仍在。云 VM 突然消失前只留在内存或尚未同步的文件，不能承诺找回。Gateway 自身重启后也走原有发现和恢复路径。

### AIO Docker 调用时序

命令 A 和 B 来自同一用户、线程和执行。首次调用时还没有容器，`get_sandbox_provider()` 按配置选中 AIO。图中的客户端是 harness 进程里的 `AioSandbox` 对象，容器 X 和 Y 分别代表两个 Docker 实例。

```mermaid
sequenceDiagram
    participant T as Agent 运行时
    participant L as 租约管理器
    participant P as AIO Provider
    participant C as AIO 客户端
    participant D as Docker 后端
    participant S as AIO 容器

    T->>L: A 鉴权通过，按用户和线程获取沙箱
    L->>P: acquire_instance_async
    P->>D: 创建 X，挂载线程工作区
    D->>S: 启动 X
    P->>S: 等待 AIO 服务就绪
    P-->>L: 返回 X 的实例引用
    L-->>T: 绑定租约，交付 X 的客户端
    T->>C: 执行 A
    C->>S: 向 X 提交一次 A

    alt X 健康，A 正常完成
        S-->>C: 返回 A 的执行结果
        C-->>T: 返回结果
        T->>L: B 鉴权通过，再次获取沙箱
        L->>P: 从内存核对已绑定的客户端
        P-->>L: X 的客户端仍可用
        L-->>T: 复用 X 的客户端
    else X 在 A 写入工作区后退出
        Note over C,S: 客户端等待 A 的结果时连接中断
        C->>P: report_failure 上报 X 的引用和 SUSPECT
        P->>P: 标记待复核，暂停发放 X 的客户端
        C-->>T: A 结果未知，未重试
        T->>L: B 鉴权通过，再次获取沙箱
        L->>P: 旧客户端不可用，重新申请实例
        P->>D: 核对所有权后检查 X
        D-->>P: 确认 X 已消失
        P->>D: 退役旧实例后创建 Y，挂载同一工作区
        D->>S: 启动 Y
        P->>S: 等待 AIO 服务就绪
        P-->>L: 返回 Y 的实例引用，逻辑 ID 相同
        L-->>T: 将租约绑定到 Y，交付新客户端
    end

    T->>C: 执行 B
    C->>S: 向当前容器提交一次 B
    S-->>C: 返回 B 的执行结果
    C-->>T: 返回结果
    T->>L: 本次执行结束，归还租约
    L->>P: 最后一个持有者退出，release_instance
    P->>P: 将健康容器放入温池，供后续复用
```

在 AIO 1.11.0 的 Docker 实测中，A 写入开始标记后容器被终止。B 首次调用即恢复成功，读到了 A 的标记。SDK 对 A 和 B 各提交一次。B 从获取沙箱到执行完成共 3.002 秒。

## 2. 检测和处理由谁决定

| Provider 能确认的事实 | 本次操作 | 后续获取 |
|---|---|---|
| 文件不存在、权限不足、命令正常退出并返回非零码 | 返回原操作错误或退出码 | 继续使用当前客户端 |
| 连接被拒绝、响应超时、控制面暂时不可用，或 Pod 为 `Unknown` | 区分“尚未提交”和“提交后结果未知” | 暂停发放可疑客户端。下次获取可做一次有截止时间的复核。仍不确定就返回可稍后重试的获取错误，保留实例与占用配额 |
| 客户端或 shell 会话已失效，远端实例仍可用 | 结束本次受影响的操作 | 由 provider 重连同一实例或新建会话。遵守既有隔离规则，对不确定的 shell 执行结果保留隔离状态 |
| 后端确认所观察的那一代实例已终止、消失或已被替换 | 从可用缓存中撤下这一代 | 后续 `acquire` 尝试发现可接管的实例，再按后端能力恢复或新建 |
| 平台明确表示实例暂停或待唤醒 | 返回平台能确认的操作状态 | 支持该状态的 provider 走原生启动或恢复路径，例如 boxd、veFaaS |

**证据必须指向发生故障的对象。** AIO Kubernetes 后端查询 Service 返回 404，与 Pod 已消失有不同含义。复核应结合现有 `inspect_runtime()` 的 Pod 存在性及实例标识。Docker 同理区分容器已退出和 daemon 无法回答。云端 SDK 的“文件 404”、PTY 会话丢失、权限错误都不能授权销毁整台机器。后端确认资源仍在但服务持续不可用时，返回可诊断的故障，沿用该 provider 的会话修复或隔离策略。[AIO 远端检查](../../../backend/packages/harness/deerflow/community/aio_sandbox/remote_backend.py) · [boxd 的机器状态确认](../../../backend/packages/harness/deerflow/community/boxd_sandbox/boxd_sandbox.py)

## 3. 接口和并发约定

保留 `get_sandbox_provider()` 和 `sandbox.use`。调用方已经有统一入口，重新选择 provider 也无法判断失联的命令有没有执行。建议把通用租约约束放在 harness，把 SDK 异常解释和物理资源操作留在 provider。普通工具扩展无法原子修改 provider 注册表和当前执行租约，因此仅靠外部插件无法覆盖这个缺口。[工厂与接口](../../../backend/packages/harness/deerflow/sandbox/sandbox_provider.py) · [工具获取入口](../../../backend/packages/harness/deerflow/sandbox/tools.py)

下表描述首期的内部契约。这里的“客户端”是 Gateway 或 harness 进程中实现 `Sandbox` 的 Python 对象，例如 `AioSandbox`。工具通过它读写文件、执行命令。远端容器或 Pod 可以在客户端断线后继续运行。第三方子类可以继续使用既有的 `acquire/get/release`。

| 契约 | 调用方与保证 |
|---|---|
| 实例引用 `SandboxInstanceRef` | 接入的 provider 在交付或复用客户端时，原子返回逻辑 ID、进程内实例标记和具体客户端。新客户端占用同一 ID 时分配新标记。若平台支持，provider 另存容器 ID、Pod UID 或云实例 ID，用于远端操作。checkpoint 仍只存逻辑 ID。进程重启后按已认证身份解析。 |
| 报告故障 `report_failure(ref, evidence)` | SDK 适配器在还能区分异常类型、知道调用是否已提交时上报。Provider 在自己的锁内核对“当前记录是否仍为 ref”。相符才标记待复核或撤下，迟到和重复通知直接忽略。现有失效回调直接接入同一路径，包括把异常转为工具结果的分支。回调离开 SDK 的 I/O 锁以后执行，内存标记使用独立短锁。 |
| 按需获取实例 `acquire_instance / acquire_instance_async` | `get/get_scoped` 以及租约快速路径只交付当前可用的实例。标记待复核后，**保留可用于重新验证的后端记录**，但快速路径返回未命中。按原有作用域串行执行的 acquire 必须先处理该记录，再决定复用或创建。并发获取共享首次复核或重建结果。复核仍不确定时记录下次可探测时间，避免流量把控制面打满。 |
| 按实例结束使用 `release_instance(ref)` | 使用者记录、待释放标记和最后一次归还均关联到该实例。Provider 在自己的锁内比较实例并预留归还操作，再在锁外关闭或放入温池。旧实例的 cancel、迟到释放和取消后的 acquire 回滚只能作用于捕获的实例。同一次资源清理可重复调用。 |

这里有两个需要一同改动的细节。

- **获取和租约绑定要连贯。** 当前存在先拿字符串 ID、随后再 `get(id)` 的入口。已接入的新路径要把实际获得的引用交给工具、Gateway 请求和上传持有者。两个执行 A、B 共用旧实例时，A 可以在下次操作绑定新实例。B 对旧实例的清理绝不能按 ID 查到并取消 A 的新命令。一次操作的清理带原绑定，整个执行退出的 `finally` 则归还该执行当前仍持有的绑定。旧代记录在最后一个持有者退出、待清理操作完成后即可回收。[执行与客户端租约](../../../backend/packages/harness/deerflow/sandbox/lease.py) · [渠道文件入口](../../../backend/app/channels/sandbox_files.py)
- **撤下本地客户端和删除远端资源分两步。** 标记失效只需要短暂锁住进程内状态。远端销毁须复用 provider 已有的所有权租约、容量记账和隔离流程，并以旧实例的物理标识或后端支持的条件操作为准。按名称删除的后端必须在持有独占所有权期间阻止同名新实例发布，直到旧实例已安全退出。无法确认时延后清理并向本次获取报告暂不可用。替换客户端但继续使用同一个远端实例时，只清理旧连接。该事件本身不触发远端销毁。慢探测及销毁在事件循环和元数据锁之外执行。[AIO 所有权与隔离](../../../backend/packages/harness/deerflow/community/aio_sandbox/aio_sandbox_provider.py)

新能力按 provider 接入。仅实现原接口的第三方 provider 仍沿用现有获取和释放路径。对于已接入的 provider，Agent、Gateway 和渠道中仍按字符串 ID 归还的旧路径须先迁移。无法判定调用者代际时，需要等旧持有者退出后才能发布同 ID 替代者。第一版由实际故障触发复核，健康路径不增加网络往返，也无需新增全局轮询器或 `auto_restart` 配置。

AIO 无法确认实例状态时抛出 `SandboxRecoveryDeferredError`，Gateway 请求获取沙箱时将它映射为 HTTP 503。若确认当前终端需要隔离，已有操作先结束，再封住旧客户端的新操作入口。持有该客户端的执行可交还自己的租约，最后一个持有者离开后才能替换仍存活的容器。隔离记录写入失败时保留待归还的具体实例，下次显式归还或同一作用域的获取可以继续清理。

## 4. 各 provider 的接入范围

| Provider | 接入时保留的既有恢复行为 |
|---|---|
| Local | 继续用宿主线程目录。文件错误直接返回给工具。没有远端实例需要探活。 |
| AIO | 本地容器及 Kubernetes provisioner 共用 AIO 适配层。连接失败可触发复核。确认终止后复用现有发现、所有权检查、隔离、挂载和就绪流程。 |
| OpenSandbox | 复用按客户端对象判定的失效回调。区分“客户端连接已结束”和“远端已销毁”。启用 `thread_workspace` 时，替换容器可重挂该线程的持久卷。 |
| E2B | 将 SDK 已记录的 `is_dead` 终态及时反映到非阻塞缓存。避免在事件循环上等待执行命令的锁。获取沿用活跃复用、温池重连、元数据发现和新建流程，重建只恢复 Gateway 已保存的线程文件。 |
| BoxLite、Tenki | 接入已有的终态回调和对象身份核对，两者继续自行决定温池探测。BoxLite 可在启动时接管遗留 VM。Tenki 继续按当前进程跟踪的实例复用。 |
| boxd | 使用已包含机器代际的沙箱 ID。已停止的机器可以重新启动。保留已有的文件操作重试规则，已提交的命令不会因恢复而再次提交。 |
| veFaaS | 保留远端发现和暂停恢复。启用线程快照时由 provider 决定可用快照、恢复点和数据范围。过渡态不触发重复创建。 |

[各 provider 的实现](../../../backend/packages/harness/deerflow/community) · [文件同步与恢复范围](../../guide/sandbox.md)

## 5. 分期交付与验收

1. **先落公共租约契约。** 用一个复用相同逻辑 ID 的假 provider 打通实例引用、并发绑定、取消、释放及异步回滚，再覆盖旧接口的第三方 provider。同步和异步工具、Gateway 请求租约、渠道上传、预热交接及无 owner 的兼容路径都应有明确归还责任。只读取既有实例的输出溢写、历史证据和取消操作，缓存未命中时仍沿用各自原有的降级行为，不能因此创建沙箱。[租约测试](../../../backend/tests/test_sandbox_leases.py) · [异步回滚测试](../../../backend/tests/test_sandbox_lease_rebind_cancellation.py)
2. **首期只接入 AIO。** 通过真实 SDK 的离线传输测试模拟连接中断，再验证当前作用域内的按需复核、归还和替换。恢复时重新应用授权、技能视图和同步约束，通过就绪检查后才交付。[AIO 测试](../../../backend/tests/test_aio_sandbox_provider.py) · [技能视图](../../../backend/packages/harness/deerflow/sandbox/skill_view.py)
3. **后续按需接入其余后端。** OpenSandbox 可接入既有的失效回调，E2B 可优先覆盖“已标死、缓存仍命中”。BoxLite、Tenki、boxd、veFaaS 各自接入原生恢复逻辑。每个后端的变更在自己的套件内验证，并同步更新用户指南中的数据保留范围。

| 必须通过的场景 | 可观察的结果 |
|---|---|
| 同一会话的 A、B 同时报告旧实例死亡并再次获取 | 旧实例只清理一次，只发布一个可用新实例。其他用户的线程不受影响 |
| 新旧实例逻辑 ID 完全相同。旧探测、fork 释放、上传结束、异步取消回滚迟到 | 新实例继续服务，命令作用域和温池不受旧代操作影响。新实例最后一个持有者退出时才归还 |
| 工具断线，后端显示 Pod `Unknown`、Service 丢失但 Pod 仍在，或另一 Gateway 已持有实例 | 当前 Gateway 不销毁它，也不重复占用容量。获取返回状态未知、稍后重试或按现有归属规则处理 |
| 可确定只丢了客户端。复核确认远端实例健康 | 重新连接原实例，保留远端工作区。健康的普通工具调用不额外探活 |
| 非幂等命令已提交，响应丢失。之后另一次工具调用获取了健康沙箱 | 原命令的提交次数为一。调用方得到结果未知。已持久化的文件按对应 provider 的规则可读 |
| fork、受限技能视图、旧 checkpoint、无沙箱的只读入口 | 原权限和用户/线程作用域仍生效。历史证据缺失按原规则降级。Local 和第三方 provider 可继续运行 |

实现阶段把这些场景折入所属模块的现有测试。公共路径先跑下面的离线用例，再跑当期接入 provider 的后端套件。合并前运行完整后端测试和阻塞 I/O 检查。

```bash
cd backend
python -m pytest -q tests/test_sandbox_leases.py tests/test_sandbox_lease_rebind_cancellation.py tests/test_sandbox_middleware.py
python -m pytest -q tests/test_aio_sandbox_provider.py tests/test_aio_sandbox_recovery_errors.py tests/test_opensandbox_provider.py
make test
make test-blocking-io
```
