# RFC #8456 第二阶段 · Durable Closure Record

**状态**　Phase 2.1–2.5 已在独立工作树实现并完成 SQLite 双模式验收。基线为 [upstream/main · 1d51adf17](https://github.com/bytedance/deer-flow/commit/1d51adf177baaa120674692837bf8addd292c46c)，承接 [RFC #8456](https://github.com/bytedance/deer-flow/discussions/8456) 与 [第一阶段只读 inventory](https://github.com/bytedance/deer-flow/pull/8520)。

[迁移 0074](../../backend/packages/harness/deerflow/persistence/migrations/versions/0074_subagent_checkpoint_writers.py) 和 [存储 API](../../backend/packages/harness/deerflow/runtime/checkpointer/subagent_closure.py) 提供建表、安装触发器、首写登记与条件关闭。[存储契约测试](../../backend/tests/test_subagent_checkpoint_closure.py) 直接调用这些接口。[执行级写入跟踪](../../backend/packages/harness/deerflow/runtime/checkpointer/subagent_writer.py) 已接入普通委派。[只读 inventory](../../backend/scripts/subagent_history_inventory.py) 会核验提交证据，使用说明见 [Sub-Agents](../guide/subagents.md#inspect-one-threads-child-history)。

## 关闭记录的提交位置

在 [`subagent_checkpoint_scope` 的 `finally`](../../backend/packages/harness/deerflow/subagents/checkpoints.py) 中，趁执行仍注册在 runtime 内，停止接纳新写入，排空已接受的操作，等待 SQLite 事务提交。**该事务的 COMMIT 是关闭生效的唯一时刻。** 之后，其他连接和重启后的同一数据库都会拒绝向该精确命名空间追加或覆盖数据。

一个有效的 Durable Closure Record（DCR）只证明这次执行对该命名空间的写入已永久结束。

| 事实 | 权威来源 | 本阶段行为 |
| --- | --- | --- |
| 子任务成功、失败、取消或超时 | `SubagentResult` | 保持现有结果和通知时机 |
| 写入已结束，后续写入受阻 | 已提交且可核验的 DCR | inventory 显示 `closed / retained` |
| 证据缺失、尚在执行或有冲突 | 未能验证 DCR | inventory 显示 `unknown / retained` |

两个分类都保留历史。此次不修改 retention、整线程生命周期、轨迹读取权限或对话 API，不新增清理入口、后台扫描或删除策略。

## 为什么需要同时跟踪执行和数据库写入

在上述基线上，进程内 Gateway 完成了一次真实 DeepSeek V4 Flash 委派。父 Agent 调用一次 `task`，隔离的 `general-purpose` 子 Agent 调用一次 `read_file`，从合成文件取回指定行。父子各两次模型请求。关闭 Gateway 后，独立进程只读重开 `full` 数据库，确认了工具结果、执行身份与父 checkpoint 引用。现有 inventory 正确地返回 `unknown / retained`。

| 观测 | 对设计的约束 |
| --- | --- |
| 35 次 `aput` 和 34 次 `aput_writes`，69 次提交确认，写入项分别为 35 和 46 | 两条路径都要登记。提交批数、输入项数和存量行数含义不同 |
| 最多同时有 10 个 saver 调用尚未返回 | 写入在等待锁之前登记，登记对象要活到实际操作结束 |
| 最后一笔提交确认 → 流关闭返回 → `COMPLETED` → 执行清理返回 → scope 注销前 → `execution_done_event.set()` | 本次成功路径在第 222 个观测事件仍有执行归属。毫秒间隔不可用作同步条件 |
| [超时回归](../../backend/tests/test_subagent_executor.py) 中，已发布 `TIMED_OUT` 时流还在清理 | 任务终态和父工具回执不能触发 DCR |
| aiosqlite 取消等待者后，排队的 COMMIT 仍能生效，独立实验 5 次一致 | 等待包装协程退出不足以证明底层已结束 |
| 在实验副本上，新连接可把 writes 从 46 行追加到 47 行，也能同 ID 覆盖 checkpoint 并维持 35 行 | `MAX(checkpoint_id)` 和行数不能证明停止写入。需要跨连接拒写及关闭前的版本核对 |

## v1 范围与身份

- 复用启动配置 `subagent_runtime.checkpoint_enabled`。只为开关开启后、经 Gateway 普通 [`task` 委派](../../backend/packages/harness/deerflow/tools/builtins/task_tool.py) 产生的新历史签发 DCR。覆盖文件 SQLite 的 `full` 和 `delta`。不改变 `batch_task`、嵌套子任务、直接 executor 调用或未启用历史的行为。
- [`task_tool`](../../backend/packages/harness/deerflow/tools/builtins/task_tool.py) 显式传递仅限服务端的委派来源和已有线程代次。[`execute_async`](../../backend/packages/harness/deerflow/subagents/executor.py) 生成执行 UUID。所有权使用宿主传入的 `thread_id`、`thread_incarnation`、`execution_id`，并与 saver 实际写入的 `checkpoint_ns` 绑定。不能从模型参数、客户端 context 或 checkpoint 元数据推导写权限。
- 只接受与 [`threads_meta.incarnation`](../../backend/packages/harness/deerflow/persistence/thread_meta/model.py) 一致的非空代次。区分显式 `None`（旧线程）、缺失和非法值，均不猜测或事后补写。`parent_run_id` 用于核对来源，provider 的 `tool_call_id` 允许复用。
- 核对真实子 saver 使用的 SQLite 文件与应用数据库是否为同一文件。默认统一配置满足条件。[旧版 `checkpointer` 配置优先](../../backend/packages/harness/deerflow/runtime/checkpointer/async_provider.py)，如果分库或无法确认同库，维持原有 checkpoint 写入，暂不签发 DCR。这样线程代次核对和关闭能用同一个事务完成。
- 期望前缀取自 [scope 构造的完整路径](../../backend/packages/harness/deerflow/subagents/checkpoints.py)。实际值只允许该完整路径或其后附加一个 `|[0-9]+` 计数段，全串精确比较，原样保存。首次写可能是 `aput_writes`。v1 每次执行只确认一个实际命名空间，符合[现有重开测试](../../backend/tests/test_subagent_checkpoint_persistence.py)。若同一次执行尝试写入第二个地址，代理在调用 saver 前拒绝该次写入，并取消整次执行的关闭资格。首次登记不能证明第二个地址可写。

## 运行时接口和控制流

### 一个执行持有一个写入跟踪对象

`subagent_checkpoint_scope` 向具备签发资格的执行返回 `CheckpointWriter`。共享受保护连接的其他执行也经由代理写入，以便隔离失败批次，但执行器收到 `None`，无法登记或关闭。代理放在继承的 `CONFIG_KEY_CHECKPOINTER` 中。每次执行独立控制准入、错误及未完成操作。

| 接口 | 约束 |
| --- | --- |
| `writer.admit(config, operation, *, writes=…)` | 在任何 await 前同步检查准入、锁定实际身份、登记底层任务。第一次登记触发一次共享的初始化，所有并发首写都等它完成 |
| `writer.producer_finished()` | 仅由当前执行显式调用。流自然耗尽、无中断，且 `close_agent_stream` 成功返回后才能置位 |
| `writer.seal()` | 同步拒绝此执行的后续写入，包含已复制上下文中尚未启动的协程。已经登记的任务继续执行 |
| `writer.drain_and_close()` | 先等待所有已登记底层任务，再核验证据并尝试关闭。成功返回 `ClosureRecord`，无历史或证据不足返回 `None`。scope 记录关闭异常，保留任务结果 |

跟踪对象从外层传给 [`_aexecute_admitted`](../../backend/packages/harness/deerflow/subagents/executor.py)。在[现有流迭代与关闭路径](../../backend/packages/harness/deerflow/subagents/executor.py) 新增 `async for … else` 标记自然耗尽，并单独记录成功关闭。提前 break、迭代异常、关闭失败、可恢复中断、超时或取消打断生产时，仍排空底层操作，但不签发。特别注意 [`GraphRecursionError` 可能转成 `COMPLETED`](../../backend/packages/harness/deerflow/subagents/executor.py)。反过来，业务失败若通过正常结束的流返回，写入证据完整时可以关闭。

```python
# 控制流示意。保留原有 context token 和 runtime 生命周期。
runtime._executions.add(task)
try:
    yield writer
finally:
    try:
        if writer is not None:
            writer.seal()
            try:
                await writer.drain_and_close()  # 内部使用 await_drained
            except Exception as exc:
                logger.warning("Unverified closure (%s)", type(exc).__name__)
    finally:
        runtime._executions.discard(task)
        _active_runtime.reset(runtime_token)
        var_child_runnable_config.reset(config_token)
```

[当前 scope 包住 capacity slot](../../backend/packages/harness/deerflow/subagents/executor.py)。此处 slot 已释放，执行仍受 [runtime 停机流程](../../backend/packages/harness/deerflow/subagents/checkpoints.py) 监督。收尾后沿用已有 `execution_done_event`。父工具可能已经返回，短暂查询到 `unknown / retained` 是允许的。不得为等待 DCR 改写已发布的终态或重试父工具。

### 两条写路径共用同一个准入点

1. 代理 `aput`、`aput_writes` 和对应同步入口，保留 `task_path`。跨线程提交和封口使用同一把短时锁。封口后同步调用立即失败，封口前已提交到所有者 loop 的调用也要等到明确成功或失败。等待时不持有这把锁，禁止在所有者 loop 内同步等待自己。
2. 底层写任务由跟踪对象强引用，调用者通过 shield 等待。用 [`await_drained`](../../backend/packages/harness/deerflow/utils/file_io.py) 的机制处理重复取消。仅底层提交明确成功后累计 `expected`，在底层任务退出后移出集合。任何失败或结果不明都留下不可被后续成功清除的失败标志。
3. `aput` 每次确认加 1。`aput_writes` 固化本批输入后按实际传入的项数累加，空批次加 0。空调用不能单独触发登记落库。只看到 writes、没有 checkpoint 或完全没写过都无法签发。
4. 排空期间不持有 SQLite 锁。所有子 saver 写单元及注册、关闭操作共用 peer 级写锁，顺序固定为 peer 写锁 → 源 saver 锁 → SQLite 写事务。普通写调用由原 saver 自行取得源锁并提交，外层不可递归持有源锁。写异常在释放 peer 写锁前完成回滚。回滚无法确认时停止复用该连接，禁止后续提交夹带未决写入。

读取与序列化接口由实际 saver 提供。`with_allowlist` 的浅拷贝共享写入跟踪对象。`delta` 继续走 [CachedHistorySaver](../../backend/packages/harness/deerflow/runtime/checkpointer/cached_saver.py)。缓存键使用序列化器合并初始授权和派生授权后的有效白名单，保留原来的线程前缀。相同策略可以命中同一条目。LangGraph 尚未公开规范化白名单的读取接口，若无法识别派生策略，该副本直接回查底层 saver。Redis 命中时使用对应的序列化器解码，客户端和统计仍由宿主持有。

## SQLite 协议

### 一张表，两种持久状态

一行同时承载首写登记和最终关闭证据。`closure_seq IS NULL` 表示尚无证明，重启后不得推断原执行仍在运行。只有关闭事务提交过的行才称为 DCR。`seal` 和 `drain` 只存在于内存，无需恢复中间状态。

```sql
CREATE TABLE subagent_checkpoint_writers (
    thread_id          VARCHAR(64) NOT NULL,
    checkpoint_ns      TEXT NOT NULL,
    thread_incarnation VARCHAR(32) NOT NULL,
    execution_id       VARCHAR(36) NOT NULL,
    parent_run_id      TEXT,
    protocol_version   INTEGER NOT NULL CHECK (protocol_version = 1),
    write_revision     BIGINT NOT NULL CHECK (write_revision >= 0),
    closure_seq        BIGINT,
    closed_at_ms       BIGINT,
    PRIMARY KEY (thread_id, checkpoint_ns),
    UNIQUE (thread_id, execution_id),
    UNIQUE (thread_id, thread_incarnation, closure_seq),
    CHECK (
        (closure_seq IS NULL AND closed_at_ms IS NULL) OR
        (closure_seq IS NOT NULL AND closure_seq > 0
         AND closed_at_ms IS NOT NULL AND write_revision > 0)
    )
);
```

物理主键匹配 LangGraph 两张表可见的地址。代次和执行 ID 用来核对归属，写入者不能靠更换代次绕过已关闭地址。`closure_seq` 按同一线程代次内的关闭提交顺序分配。`closed_at_ms` 使用 UTC 毫秒，仅供展示。表内不保存提示词、工具参数、消息、凭证或 checkpoint 内容。

**建表与安装。** 使用 DeerFlow ORM 模型和 [Alembic 迁移](../../backend/packages/harness/deerflow/persistence/migrations/AGENTS.md) 管理这张表。新库由 `create_all` 创建，已有库随升级建空表，无历史回填。仅 SQLite 启用以下协议，其他后端不安装触发器或启动跟踪。应用表初始化早于 LangGraph 建表，见 [Gateway 启动顺序](../../backend/app/gateway/deps.py)。确认同库后，在 peer saver 完成 `setup()` 后、接受委派前，持有 `BEGIN IMMEDIATE` 安装并核验四个持久触发器。它们依赖两张 LangGraph 表，不能仅靠 ORM 创建时的钩子。

首次安装要求写入跟踪表为空。启动、关闭和 inventory 都要比对 `sqlite_schema` 中四个触发器的目标表与版本化 SQL 定义，不能只比名称。已有登记时如发现缺失或定义不符，禁止静默重建并追认旧证据。启用此功能时启动检查必须明确报错，离线 inventory 降级为未知。关闭开关只停止跟踪新任务，已有地址的数据库保护继续生效。v1 信任宿主及数据库 schema 的管理者，不承诺抵御手工篡改数据库文件。

显式启用历史的嵌入式调用方默认没有签发权限，启动时不安装触发器，也不要求迁移至 `0074`。数据库中已由 Gateway 安装的触发器继续生效。现有整线程删除流程保留登记行和物理地址保护。即使 inventory 已无可显示的历史，非空登记表仍阻止降级。

### 首写登记

在实际首写前，首次初始化取得 [源 saver](../../backend/packages/harness/deerflow/runtime/checkpointer/seed.py) 的连接和锁。用 `BEGIN IMMEDIATE` 核对当前线程代次，确认该地址在 `checkpoints`、`writes` 和跟踪表均未使用，并确认执行 ID 未被另一地址占有。用普通 `INSERT` 创建 `write_revision = 0`、`closure_seq = NULL` 的登记行并提交。禁止 `REPLACE`、接管重启遗留行或先写历史再登记。

遇到已有所有者或已有历史的地址，拒绝发生冲突的写调用，保护原历史。未满足 v1 条件的执行沿用原本的写入方式。仅对已确认无冲突的新地址，登记本身失败且已确认事务回滚时可继续原始写入，本次执行永久降级为未知，不能从第二批写重新开始计数。所有权冲突、无法排除冲突或事务结果不明时不得改走无保护写入。

### 每次写入都参与版本核对

下面给出 `checkpoints` 上的两个触发器。对 `writes` 将触发器名称和目标表中的 `checkpoints` 一并替换为 `writes`，其余 SQL 相同。触发器跟随数据库文件，无需每条连接注册 Python 函数。

```sql
CREATE TRIGGER df_dcr_v1_checkpoints_insert
BEFORE INSERT ON checkpoints
WHEN NEW.checkpoint_ns <> ''
BEGIN
    SELECT RAISE(ROLLBACK, 'subagent checkpoint writer closed')
    WHERE EXISTS (
        SELECT 1 FROM subagent_checkpoint_writers
        WHERE thread_id = NEW.thread_id AND checkpoint_ns = NEW.checkpoint_ns
          AND closure_seq IS NOT NULL
    );
    UPDATE subagent_checkpoint_writers
       SET write_revision = write_revision + 1
     WHERE thread_id = NEW.thread_id AND checkpoint_ns = NEW.checkpoint_ns
       AND closure_seq IS NULL;
END;

CREATE TRIGGER df_dcr_v1_checkpoints_update
BEFORE UPDATE ON checkpoints
WHEN EXISTS (
    SELECT 1 FROM subagent_checkpoint_writers
     WHERE (thread_id = OLD.thread_id AND checkpoint_ns = OLD.checkpoint_ns)
        OR (thread_id = NEW.thread_id AND checkpoint_ns = NEW.checkpoint_ns)
)
BEGIN
    SELECT RAISE(ROLLBACK, 'in-place update of tracked subagent history');
END;
```

`BEFORE INSERT` 在实际插入前逐项执行，覆盖当前 saver 的 `INSERT OR REPLACE` 和 `INSERT OR IGNORE`。被忽略的重复项也计一次尝试。同一事务回滚时计数同步回滚。使用 `RAISE(ROLLBACK)` 是为了让错误批次中已执行的语句一起撤回。当前 saver 不需要原地 UPDATE，故同时保护旧键和新键，拒绝对已登记历史的原地更新或移入。根命名空间和未登记地址的数据保持原有行为。

**为什么保留两个计数。** 内存中的 `expected` 仅记录本执行已确认的输入项，数据库中的 `write_revision` 记录所有连接已提交的逐项尝试。两次真实验收都得到 35 + 46 = 81，提交确认仍为 69 批。另一连接即使只覆盖同 ID、未改变总行数，也会使版本超出本执行预期。禁止在排空后从数据库读一个数字当作 `expected`。

### 关闭事务

先同步 seal，等待已登记操作全部结束。确认生产者结束、至少一个 checkpoint 写入成功、无失败标记和命名空间歧义。之后取得源 saver 的写事务。**不要在该事务中再调用会自行提交的 saver 方法。**

1. `BEGIN IMMEDIATE`。校验协议版本、保护触发器、登记身份和当前 `threads_meta.incarnation`。在同一快照中，只检查精确地址的元数据，沿用 [inventory 的防御性解析](../../backend/scripts/subagent_history_inventory.py)。用 Python 解码每个 checkpoint 的 UTF-8 JSON，保留重复键，比较完整的顶层身份键和值，避免旧版 SQLite 在转义 NUL 处截断字符串。服务端执行 ID 必须恰好出现一次，父运行标识最多出现一次，两者都要与宿主身份匹配。即使重复值相同也拒绝签发，inventory 对旧凭证执行相同检查。要求至少一个 checkpoint，且每个 writes 引用都有对应 checkpoint。任何不确定都回滚。
2. 以下 SQL 表达完整条件。实际实现先在 `BEGIN IMMEDIATE` 内验证归属、版本及历史，再在同一事务中按地址、版本及未关闭状态更新。绑定的 `:expected` 来自执行自身的确认计数，时间由宿主生成。SQLite 串行化写事务，同线程同代次并发完成的子任务会得到不同的关闭序号。

```sql
UPDATE subagent_checkpoint_writers
   SET closure_seq = (
       SELECT COALESCE(MAX(closure_seq), 0) + 1
         FROM subagent_checkpoint_writers
        WHERE thread_id = :tid AND thread_incarnation = :inc
   ), closed_at_ms = :utc_ms
 WHERE thread_id = :tid AND checkpoint_ns = :ns AND execution_id = :eid
   AND thread_incarnation = :inc AND parent_run_id IS :run
   AND protocol_version = 1 AND closure_seq IS NULL
   AND write_revision = :expected AND write_revision > 0
   AND EXISTS (SELECT 1 FROM threads_meta
                WHERE thread_id = :tid AND incarnation = :inc)
   AND EXISTS (SELECT 1 FROM checkpoints
                WHERE thread_id = :tid AND checkpoint_ns = :ns);
```

3. 首次关闭要求 `UPDATE … RETURNING` 恰好命中一行。已有关闭记录会在更新之前核对身份、父运行、协议、预期计数及历史。完全一致才返回原序号和时间。其他情况回滚，记录原因，维持未知。
4. 持有任务直到 COMMIT 或回滚结果落定。关闭事务异常只影响证据，按原因记结构化日志，不能从 scope 抛出新的准入异常覆盖执行结果。保留上层原始异常及取消。提交结果不明时本次不宣告成功，重开后以数据库为准。

| 时序或故障 | 唯一允许的结论 |
| --- | --- |
| 外部写先提交 | 数据库版本超出 `expected`，关闭条件不成立 |
| 关闭先提交 | 后续写在触发器中被拒绝，重开连接同样有效 |
| 暂停在关闭事务内 | 并发读者只看到提交前状态，其他写者等待或遇到 busy |
| 进程在提交前退出、流异常、只有 OPEN 行 | `unknown / retained`，不按超时或年龄补证 |
| 已提交，调用者收到取消或未收到确认 | 重开后验证成功可显示 `closed / retained`，无需重写记录 |
| 无实际历史 | 不产生可见 inventory 条目，孤立登记行不能作为历史存在的依据 |

## 第一阶段 inventory 的兼容改动

[`inspect_thread`](../../backend/scripts/subagent_history_inventory.py) 继续以 `mode=ro` 打开文件。显式 `BEGIN` 固定一个 WAL 快照，覆盖 schema 探测、现有两表独立聚合、线程代次及 DCR 查询。兼容旧库时先探测表和列，再选择查询，不能让缺表的 SQL 参与预编译。独立脚本使用四个触发器名称、目标表和完整 SQL 的有序摘要核验 v1 定义。它只依赖 Python 标准库，沿用原有 CLI 参数，不读取消息载荷。

- 以历史聚合为主，按精确地址匹配登记。校验当前代次、执行 ID、父运行、协议版本、关闭字段、触发器及历史一致性。遇到同一个 execution 对应多个实际地址时全部显示未知。禁止将旧表中仅靠命名规则猜出的 ID 用作可信身份。
- 保留原字段与计数语义。成功时将 `status` 设为 `closed / retained`，并增加 `closure_seq` 与 `closed_at_ms`。未知时保留 `unknown / retained` 及原有缺失、冲突原因，两个新字段省略。不存在有效 DCR 时不能根据行数、静默时间或任务终态补签。
- 无 DCR 表的旧库仍走原逻辑。表或保护定义不兼容、已登记未关闭、代次不符等情况分别给出可理解的 `reason`。读数据库本身失败时按现有 CLI 约定返回错误，不伪造空结果。
- `closure_seq` 表示同一线程代次的关闭提交顺序。报告不输出任何“可清理”字段。

## 实施顺序与验收

各阶段的核心场景均有回归测试。只有执行生命周期与存储协议接通后，普通委派才能生成关闭记录。

| 顺序 | 实现位置 | 验收覆盖 |
| --- | --- | --- |
| 1. 存储协议 | `persistence` 中的 ORM 和 revision，`runtime/checkpointer/subagent_closure.py` 中的事务与触发器 | 新库、旧库、旧配置分库、重复启动、保护定义漂移、开关关闭、应用迁移链兼容。根和无关命名空间继续可写 |
| 2. 跟踪写入 | `subagents/checkpoints.py` 与执行级 saver 代理 | 两条异步和同步入口、`with_allowlist` 克隆、并发首写、writes 先到、重复忽略、同 ID 覆盖、回滚、迟到调用和两个独立连接 |
| 3. 绑定执行 | `task_tool.py`、`subagents/executor.py` 及 scope 收尾 | 正常完成、自然结束的业务失败、超时先发布、重复取消、流关闭异常、递归上限转成功、未获 slot、运行时停机。关闭异常不得改变原任务结果 |
| 4. 只读可见性 | `scripts/subagent_history_inventory.py`、[使用说明](../guide/subagents.md) 与模块指南 | 保留旧 CLI 及 WAL 一致快照测试，覆盖缺表、冲突、仅 writes、旧代次、重开、重复关闭。只读进程不引入额外依赖 |

**端到端验收。** [离线 Gateway 集成测试](../../backend/tests/test_subagent_checkpoint_persistence.py) 使用真实的父图、`task`、隔离执行循环、工具和 SQLite。分别在 `full` 和 `delta` 下运行两轮并发子任务，复用 provider 调用 ID，按实际写入的完整路径匹配。同一节点连续调用两次 `task` 的实测中，每种模式四个地址里均有两个带 `|1` 后缀。关闭一名子任务时另一名仍可写，父线程可继续下一轮。新进程重新打开数据库，使用正确的状态 schema 读回每个子任务的工具结果和父引用。在数据库副本中重复确认八条关闭记录，序号和时间均未改变，两个写入口的 16 次迟到写入全部被拒绝。使用屏障控制事务顺序，不依赖 sleep。对 COMMIT 前后进程退出分别做故障注入。

**本次已验证的 SQL 边界。** 在 SQLite 3.45.3 的一次性 WAL 数据库中采用上面的建表和触发器定义，将实测的 35 行 checkpoint 和 46 行 writes 作为新地址的输入重放，得出版本 81。两个连接验证了条件更新、撤销未提交关闭、重复条件更新没有分配新序号、整批回滚、外部写先行、关闭先行、重开拒写、原地更新保护以及兄弟任务独立写入。该实验只验证存储原语，没有从旧库补签 DCR。

**Phase 2.1 存储层重放。** 在新的临时库中，通过 `register` 显式登记新执行，按原采集顺序使用实际 SQLite saver 重放 69 个批次。`close_writer` 以 81 为预期版本生成序号 1。关闭连接、重开和重复确认后，序号与时间不变。迟到的 `aput` 和 `aput_writes` 都被拒绝。只读核验仍有 35 行 checkpoint、46 行 writes，`PRAGMA quick_check` 返回 `ok`。原实验库只读，未再次调用模型。

**最终运行验收。** 在两个独立的新库上，DeepSeek V4 Flash 各完成一次 `task` → `read_file` 委派。`full`、`delta` 均有 35 次 `aput` 和 34 次 `aput_writes`，共 69 批、81 项，关闭序号均为 1。新进程按相应 schema 只读重开，核对父 checkpoint 引用、合成文件指定行、子工具结果和父输出。两份内存副本分别拒绝对 `checkpoints` 和 `writes` 的迟到覆盖。提交前强制退出的测试重开为 `unknown / retained`，提交后强制退出重开为 `closed / retained`。

**成本与观测。** 每次具备完整证据的执行额外使用登记与关闭两个事务。逐项计数与历史写入同事务。关闭仅核验精确地址的元数据和关联键。日志分别记录排空与关闭耗时，以及未核验原因。真实委派的关闭事务从调用至收到 COMMIT 确认分别约为 1.42 ms 和 1.45 ms，样本仅供定位开销。

本机离线对照每组预热一轮，再计时五轮，每轮两名子任务并发。仅存历史组在隔离实验进程中停用 DCR 安装。表中耗时为毫秒，父工具含轮询等待。后台同时运行回归，样本不用于推断生产吞吐量。整个对比未观测到 SQLite `BUSY` 或 `LOCKED`。

| 模式 | 子任务历史 | 父任务中位数 | 每轮较慢子任务的耗时中位数 | 子任务写锁等待 P95 |
| --- | --- | ---: | ---: | ---: |
| full | 关闭 | 5019.4 | 173.1 | — |
| full | 仅存历史 | 5024.8 | 296.5 | — |
| full | 历史与 DCR | 5023.2 | 287.1 | 49.5 |
| delta | 关闭 | 5020.5 | 141.4 | — |
| delta | 仅存历史 | 5030.1 | 221.5 | — |
| delta | 历史与 DCR | 5028.5 | 259.7 | 48.9 |
