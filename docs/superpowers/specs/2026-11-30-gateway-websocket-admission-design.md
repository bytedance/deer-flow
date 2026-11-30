# Gateway 对线程 WebSocket 的连接校验

Browser Live 使用 [Gateway 线程流校验器](../../../backend/app/gateway/stream_auth.py)。桌面流是 [Computer Use RFC #8722](https://github.com/bytedance/deer-flow/issues/8722) 提出的后续使用场景。实施步骤见[配套计划](../plans/2026-11-30-gateway-websocket-admission.md)。

## 要解决的问题

Browser Live 的 WebSocket 握手走不到 Gateway 的 HTTP 认证和 CSRF 中间件。迁移前，由浏览器路由解析登录会话、检查网页来源、核对线程写权限和所有者。历史上，线程写权限与停用账号的处理都曾需要专门更新这个入口。Computer Use 提议增加第二个可以接收用户输入的桌面流。两个入口应沿用同一套登录和授权判定。[Browser Live 实现](../../../backend/app/gateway/routers/browser.py) · [写权限修复 #5621](https://github.com/bytedance/deer-flow/pull/5621) · [账号停用 #6566](https://github.com/bytedance/deer-flow/pull/6566)

## 连接时序

两张图中的四项校验都按顺序执行，遇到第一项拒绝就结束握手。

### 迁移前 · Browser Live 路由负责校验

```mermaid
sequenceDiagram
    participant C as 工作区客户端
    participant B as Browser Live 路由
    participant S as 浏览器会话

    C->>B: 请求连接当前线程的浏览器
    B->>B: 验证登录身份，再检查 Origin
    B->>B: 核对线程写权限，再核对精确所有者
    alt 任一校验拒绝，立即结束
        B-->>C: 拒绝握手
    else 校验通过且浏览器功能就绪
        B-->>C: 接受连接，协商帧格式
        B->>S: 获取该线程的浏览器会话
        S-->>B: 画面
        B-->>C: 发送画面
    end
```

### 迁移后 · Gateway 统一校验，功能路由接受连接

每次请求只进入一个功能路由。路由通过 Gateway 进程内的函数调用完成校验。Browser Live 首先迁移，图中最后的桌面输入属于 #8722 后续接入场景。

```mermaid
sequenceDiagram
    participant C as 工作区客户端
    participant R as 功能路由（浏览器或桌面）
    participant G as Gateway 校验器

    C->>R: 请求连接当前线程的浏览器或桌面
    R->>G: 传入连接、线程 ID 和所需写权限
    G->>G: 验证登录身份，再检查 Origin
    G->>G: 核对所需权限，再核对精确所有者
    alt 任一校验拒绝，立即结束
        G-->>C: 拒绝握手
        G-->>R: 返回 None，路由结束
    else 校验通过
        G-->>R: 返回已认证用户，连接仍待接受
        R->>R: 检查功能是否就绪
        opt 功能就绪
            R-->>C: 接受连接，开始传输画面
            opt 后续 Cua 桌面输入
                C->>R: 发送键盘或指针操作
                R->>R: 检查授权期限与当前控制者，再决定是否执行
            end
        end
    end
```

## 接口与责任

Gateway 内部函数 `authorize_owned_thread_stream(websocket, thread_id, *, required_permission)` 接收经过 FastAPI 校验的 `ThreadId` 和服务端选定的权限。函数批准时返回已登录的 `User` 或 auth-disabled 模式已有的合成用户（`SimpleNamespace`），连接仍处于待接受状态。对于下表列出的拒绝，它调用一次 `websocket.close(code=...)` 并返回 `None`，路由随即结束。

```python
user = await authorize_owned_thread_stream(websocket, thread_id, required_permission=Permissions.THREADS_WRITE)
if user is None:
    return
# Browser Live 继续检查功能是否可用，然后接受连接并协商帧格式。
```

这个入口用于要求**精确线程所有者**的流。浏览器 HTTP 导航与流校验共用一个所有者判定函数。Browser Live 支持在同一连接上观看和输入，因此连接时统一要求 `threads:write`。帧协议、功能开关和浏览器会话的获取与释放由浏览器路由负责。[HTTP 与 WebSocket 路由](../../../backend/app/gateway/routers/browser.py)

## 握手契约

Gateway 按表中顺序执行。任一步拒绝都发生在 `accept()`、帧发送和会话获取之前。表中的数字是应用交给 ASGI 的关闭码；实际部署中，握手被拒可能表现为 HTTP 拒绝响应。

| 顺序 | 判定 | 失败结果 |
| --- | --- | --- |
| 1. 解析身份 | 读取 `access_token` cookie，解码、查用户，通过 `validate_resolved_session_user` 核对令牌版本和账号状态。沿用现有 auth-disabled 模式的本地用户回退。 | 无可用身份时 `4401` |
| 2. 校验 Origin | 沿用当前策略。允许未提供 Origin 的客户端、配置中明确允许的来源，以及与目标 host 和端口匹配的来源。目标 host 按现有代理规则取 `X-Forwarded-Host` 首值或 `Host`。 | 无法解析或来源不被允许时 `4403` |
| 3. 核对路由权限 | 每次握手调用 `resolve_route_permissions(user, is_internal=False)`，包括 auth-disabled 用户。由现有授权解析器执行操作方配置的失败策略。 | 缺少所声明权限时 `4403`。解析器向外抛出普通异常时记录一次带堆栈的告警并关闭为 `4501` |
| 4. 核对所有者 | 用用户 ID 限定线程查询，并核对返回记录的 `user_id` 与当前用户 ID 完全一致。身份验证、权限求值和所有权检查在每次重连时重新执行。 | 缺少线程存储、记录不存在、所有者为空或不匹配时统一 `4404` |

权限解析处的异常处理范围与现有路由一致。任务取消向上传播；身份或线程存储抛出的意外异常也沿现有异常路径退出。业务路由只在拿到用户后继续。校验器本身不持有桌面、浏览器或锁。[共享会话校验](../../../backend/app/gateway/deps.py) · [路由权限解析](../../../backend/app/gateway/authz.py)

## 与 Computer Use 和扩展的衔接

#8722 提出的第一方桌面流可以直接调用该函数。握手解决“此人能否连接此线程”；桌面模块仍须在处理输入时判断授权期限、当前控制者以及人工接管状态，因为它们在连接期间可能变化。当前交付限于 Gateway 内部校验和 Browser Live 迁移。

第三方扩展注册 WebSocket 涉及另一份公共契约。将来若支持，应由 Gateway 的注册或分发入口在扩展处理器获得连接前强制运行校验。暴露一个可选调用的函数无法提供这项保证。现有扩展路由拒绝测试作为本次迁移的边界验收。[扩展路由预检](../../../backend/packages/harness/deerflow/extensions/gateway.py) · [扩展路由测试](../../../backend/tests/test_extension_gateway_wiring.py)

## 验收

- 路由级测试通过实际 Browser Live 入口验证拒绝顺序、关闭码、只读身份和非所有者的处理；拒绝路径不会获取浏览器会话。
- 已授权连接继续执行功能开关和运行时检查。二进制 JPEG、旧版 JSON 帧、用户输入和断线清理沿用现有行为。
- HTTP 导航和 WebSocket 对历史空所有者记录给出一致的访问决定。复用校验的 Gateway 路由无需导入 Browser Live 或 Playwright。
