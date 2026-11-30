# Gateway WebSocket 连接校验实施计划

交付目标是将 Browser Live 的线程连接校验移入 Gateway 的 `stream_auth.py`，为后续桌面流提供同一入口。关闭码、执行顺序和责任边界以[设计规格](../specs/2026-11-30-gateway-websocket-admission-design.md)为准。本计划可作为独立 PR 实施，验证时只需现有 Browser Live。

## 1. 记录 Browser Live 的行为基线

- [x] 修改后端前，按[后端指南](../../../backend/AGENTS.md)在 `backend/` 运行 `make test` 和 `make test-blocking-io`，记录完整基线。下面列出迭代期间使用的聚焦测试；保留路由级调用，以便发现路由跳过校验的回归。
- [x] 在 [test_browser_router.py](../../../backend/tests/test_browser_router.py) 补充一个具有双重拒绝条件的用例：未认证且来源不被允许时，应用先以 `4401` 结束，线程存储和浏览器会话均未被访问。保留现有 Origin、所有者以及 HTTP 空所有者用例。
- [x] 核对 [只读账号测试](../../../backend/tests/test_browser_readonly_security.py) 对写权限、授权提供方失败策略、重连和取消的现有断言。下列命令分开运行普通与阻塞 I/O 测试。

```sh
cd backend
python -m pytest -q tests/test_browser_router.py tests/test_browser_readonly_security.py \
  tests/test_admin_users_router.py::test_browser_ws_authenticator_rejects_suspended_session \
  tests/test_thread_id_route_contract.py::test_browser_websocket_rejects_noncanonical_thread_id \
  tests/test_extension_gateway_wiring.py::test_contributed_websocket_route_is_rejected_until_host_auth_wraps_it
python -m pytest -q tests/blocking_io/test_router_config_reads.py -k browser
```

以上命令使用后端项目的 Python 环境。后续步骤均在 `backend/` 内运行。

## 2. 提取校验并迁移两个现有调用点

- [x] 新建 `app/gateway/stream_auth.py`，从 [routers/browser.py](../../../backend/app/gateway/routers/browser.py) 移入身份解析、Origin 判断和精确所有者查询。实现规格中的 `authorize_owned_thread_stream`，将所需权限设为必传的关键字参数。复用现有会话用户校验、Origin 规范化与权限解析器。
- [x] 在 `browser_stream` 的第一步调用该函数，显式传入 `Permissions.THREADS_WRITE`。让 `navigate_browser` 继续使用同一个所有者查询。浏览器路由继续在工作线程读取功能开关，在帧格式协商时调用 `accept()`，并负责运行时导入、用户上下文和断线清理。
- [x] 在现有测试文件中，将身份、Origin 和权限测试替身改到实际查找符号的模块。检查 [停用账号测试](../../../backend/tests/test_admin_users_router.py) 的直接导入、[阻塞 I/O 测试](../../../backend/tests/blocking_io/test_router_config_reads.py) 的 `browser_access` fixture，以及只读账号测试中的日志断言。权限解析异常的诊断随新模块调整，仍断言仅有一条记录且含原异常堆栈。
- [x] 在现有浏览器测试中直接覆盖新入口的成功分支：精确所有者具有所声明权限时返回该用户，校验器既未接受也未关闭连接。用两种已注册权限验证参数确实参与决策。另覆盖线程存储抛错时异常向上传播、会话尚未获取。

## 3. 验证并交付

- [x] 重跑第 1 步的两个命令。核对真路由的拒绝码、拒绝顺序，以及成功路径的帧格式、输入派发、取消和断线释放；同时确认扩展贡献 WebSocket 的拒绝用例仍通过。
- [x] 运行下面的仓库检查，并与第 1 步的基线对照。已核对校验器的依赖，浏览器运行时仅由功能路由加载。

```sh
make lint
make test
make test-blocking-io
```

本次验证中，65 项聚焦测试和 116 项认证、CSRF 及入口路由测试通过，`make lint` 通过。离线全量为 42,492 项通过、3 项失败。钉钉停止和 boxd 用例在修改前的全量基线中也失败，内存预筛选的同一断言在原始提交单跑时也失败。本地配置下的阻塞 I/O 套件在迁移前后均有 1 项子代理用例失败；隔离检出中该套件 501 项通过、1 项跳过。

本次 PR 的交付点是 Browser Live 使用并验证了公共校验入口。#8722 实现第一方桌面流时可接入该入口，并在自己的会话测试中覆盖授权到期和人工接管。[Computer Use RFC](https://github.com/bytedance/deer-flow/issues/8722)
