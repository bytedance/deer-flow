# Spec：DDG `web_search` 域名过滤与共享匹配助手

日期：2026-12-01
状态：已实现（`feat/ddg-domain-filters` 分支）
上游议题：[bytedance/deer-flow#8666](https://github.com/bytedance/deer-flow/issues/8666)
评审结论：**PROCEED，仅限本 spec 的域名过滤范围**。

## 1. 目标与验收一句话

让默认的 DDG `web_search` 支持复用 Serper 域名规则的部署级 `include_domains` / `exclude_domains` 配置；未配置或配置为空列表时，请求、结果顺序和 JSON 行为保持现状。

这里的“一致”仅指共享域名校验、主机匹配、排除优先和启用过滤后的空结果语义；DDG 不复制 Serper 的 `site:` 查询改写或过滤后的 `[:max_results]` 截断。

本变更只解决**搜索来源选择**。它不承诺改善 DDG 的排名或语义相关性，也不迁移任何 provider 的返回 envelope。

## 2. 已核实的现状与问题

| 项目            | 当前行为                                                                   | 证据                                                                      |
| --------------- | -------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| 默认 provider   | `config.example.yaml` 默认启用 DDG，无需 API key                           | `config.example.yaml:980-987`                                             |
| DDG 配置        | 只读取 `max_results`、`region`、`safesearch`、`backend`                    | `backend/packages/harness/deerflow/community/ddg_search/tools.py:194-204` |
| DDG 输出        | `{query,total_results,results}`，结果行使用 `title/url/content`            | 同文件 `:222-237`                                                         |
| Serper 域名规则 | 已有域名校验、IDNA 归一化、精确主机/子域匹配和排除优先                     | `backend/packages/harness/deerflow/community/serper/tools.py:110-171`     |
| Serper 上游召回 | 另外把过滤条件改写为 Google `site:` 查询；本地匹配仍是最终边界             | 同文件 `:142-152,397-424`                                                 |
| URL 安全        | DDG 在输出前调用 `safe_public_result_url`，不把域名过滤等同于 URL 安全策略 | `ddg_search/tools.py:222-229`                                             |

Issue 中的低相关 DDG 结果已在当前实现上复现。该现象证明默认搜索可能产生低质量结果，但**不是**引入词法相关性评分的充分证据，也不是本 spec 要解决的问题。

复核实测记录（2026-12-01；动态网络检查，不纳入 CI），等价复现命令如下：

```bash
cd backend
uv run python - <<'PY'
import json
from ddgs import DDGS

results = DDGS(timeout=30).text(
    "2026年11月25日 有趣的冷知识 历史上的今天",
    region="cn-zh",
    safesearch="moderate",
    backend="auto",
    max_results=5,
)
print(json.dumps(list(results or []), ensure_ascii=False, indent=2))
PY
```

当日结果仍包含 `kanliao23.cyou`、Instagrammen 日期戳页、`fmprc.gov.cn` 等低相关或无关结果。同批结果的 `href` 均为直连 `https://...`，未出现 `//duckduckgo.com/l/?uddg=` 包装。DDG 结果会随时间漂移，本记录只固定复核日期、参数和当时现象，不作为 CI 的固定结果断言；离线测试使用 §8.2 要求的真实形态 fixture。

## 3. 语义消费者与最小变更

| 新增物                       | 生命周期所有者                         | 本变更内的消费者      | 消费后的行为                                          | 移除后的失败场景                                     |
| ---------------------------- | -------------------------------------- | --------------------- | ----------------------------------------------------- | ---------------------------------------------------- |
| `search_filters.py` 共享助手 | harness 的 bundled community providers | DDG 与 Serper         | 两个 provider 使用同一套域名规范化与 URL 主机匹配规则 | DDG 无法复用既定规则，或复制第二套实现并产生语义漂移 |
| DDG `include_domains`        | operator 的 `web_search` 工具配置      | DDG `web_search_tool` | 只保留指定主机及其子域的结果                          | 默认 provider 无法限制搜索来源                       |
| DDG `exclude_domains`        | 同上                                   | DDG `web_search_tool` | 删除指定主机及其子域的结果，并优先于 include          | 默认 provider 无法排除已知垃圾来源                   |

不新增 `provider`、`dropped_results`、`snippet` 别名或其他输出字段：本切片没有需要它们的新消费者，现有 DDG envelope 已能表达过滤后的结果集。

## 4. 配置契约

在 DDG 的现有 `web_search` 配置项下增加两个可选键：

```yaml
tools:
  - name: web_search
    group: web
    use: deerflow.community.ddg_search.tools:web_search_tool
    max_results: 5
    # include_domains: [docs.python.org, developer.mozilla.org]
    # exclude_domains: [ads.example.com]
```

两个键都只是部署配置，**不进入模型可见的工具参数**。模型 schema 继续只有 `query`、`max_results`、`time_range`。

`include_domains` 是上游返回后的纯本地过滤器：只删除不匹配结果，不补充召回、不改写为 `site:` 查询，因此可能返回 0 条；它不是“只在域名内搜索”的上游检索指令。

规则与 Serper 当前契约一致：

- 每个键必须是列表，最多 10 项（去重前）；省略或 `[]` 表示该类限制不生效。
- 任何非列表值（包括数字、布尔值、显式 `null`、字符串和映射）或含非法项的列表均为配置错误。
- 只接受 DNS 域名，不接受 scheme、path、port、wildcard、userinfo、查询操作符、IP literal 或单标签主机。
- 域名忽略大小写，允许移除一个末尾点；Unicode 域名按现有 IDNA 规则归一化为 A-label。
- 标签长度、总长度、连字符和点分结构沿用 Serper 当前校验，不另造一套规则。
- 归一化后去重，保留首次出现顺序。
- 主机匹配只接受完全相等或以 `.` 为边界的子域：`example.com` 匹配 `www.example.com`，不匹配 `notexample.com` 或 `example.com.evil.com`。
- `exclude_domains` 优先；同一主机同时命中 include 和 exclude 时必须排除。
- 未配置或两个列表均为空时，不得运行结果 URL 域名筛选；现有畸形 URL 行的保留/清洗行为因此逐字节不变。

这是新增的可选 tool extra，不需要配置迁移，也不提升 `config_version`。示例配置及 §7 列出的用户文档必须同步更新。

## 5. 实现设计

### 5.1 提取共享助手，保留 Serper 的 provider 专有逻辑

新增：

```text
backend/packages/harness/deerflow/community/search_filters.py
```

将 Serper 当前下列通用逻辑移入该模块，并改为供两个 provider 使用的模块内公开函数：

```python
normalize_domain(value: object) -> str
domain_list(extra: Mapping[str, object], name: str) -> list[str]
matches_domain_scope(value: object, include: list[str], exclude: list[str]) -> bool
```

- `_decode_ipv4` 及其混淆 IPv4 识别逻辑作为模块私有实现一并移动，不能在提取时丢失。
- 模块 docstring 必须说明：这是**来源选择**，不是 DNS 解析、重定向检查或 fetch 权限策略。
- `normalize_domain` 必须先对原始输入执行 `idna.uts46_remap`，再对 Unicode 标签和 A-label 使用 IDNA2008；配置域名与结果 host 都不得预先 lowercase。除 `straße.example` 两种拼写外，`ΤΕΛΟΣ-2026.example` 与 `xn---2026-09d6b6azbg.example` 的两个配对方向也都必须匹配。
- 普通 ASCII 标签继续使用既有 DNS-label 校验，不因整域 IDNA 校验新增拒绝；`ab--docs.example.com` 及它与 A-label 的混合域名必须保持可用。
- Serper 改为调用共享助手，删除原有重复实现。实际移除 `from ipaddress import IPv4Address, ip_address`；`re` 仍用于 HTTP date 重试解析，`urlparse` 仍用于 endpoint 校验，不得一并删除。
- Serper 的 `_domain_query`、500 字符预算、Google `site:` 操作符、重试、错误和 image search 行为全部留在 Serper；本变更不把它们泛化。
- 共享助手不做网络或文件 I/O，不读取全局配置。
- 本次不修改 `url_safety` 或其 `_decode_result_ipv4` 所有者；共享模块保留私有 `_decode_ipv4` 副本，并在注释中注明它与 `url_safety._decode_result_ipv4` 的同步关系。复核比对的 24 个边界输入上两者输出一致，差异在调用方策略而非解码算法；后续如需去重，可独立提取中性 `ip_literals` 模块并单独验证两侧，不属于本切片。
- `matches_domain_scope` 的 userinfo 分支必须保持“返回 `False`”，不得改成 `raise`；`test_provider_credentials_single_owner.py` 的递归 census 会扫描新模块，不能为通过 gate 而放宽该测试。

提交边界：

1. commit 1 = `search_filters.py` + 其 owning suite `test_search_filters.py` + Serper switch + `test_provider_credentials_single_owner.py` 的 docstring 引用更新，不加入 DDG 新行为或配置；当前四个 Serper 测试文件必须全部零改动通过。
2. commit 2 = DDG 行为、测试与文档，并随 DDG 消费者一起引入 `test_search_filters_single_owner.py`，把 Serper 提取的回归风险与 DDG 新行为隔离评审。

不在 commit 1 引入临时的 `SHARED_OWNER_PROVIDERS = {"serper"}` gate；commit 2 直接引入双消费者集合，避免为随即扩张的集合制造中间契约。

采用共享模块的依据是存在两个同变更接入的现实消费者，而不是为了未来 provider 预留抽象。

### 5.2 DDG 调用顺序

`ddg_search.tools.web_search_tool` 按以下顺序执行：

1. 读取现有工具配置及 `include_domains` / `exclude_domains`。
2. 在调用 `_search_text` 之前解析并校验两个列表。校验失败时：
   - 返回 `{"error": "<字段级错误>", "query": <原始 query>}`；
   - 不构造 DDGS client，不发起搜索；
   - `error` 字符串只含字段名和通用原因，不包含 query、任何已配置域名值或原始非法值；顶层 `query` 字段仍按现有错误 envelope 保留；
   - 使用模块 provider logger（`deerflow.community.ddg_search.tools`）调用 `logger.error` 恰好一次；日志不得包含 query、任何域名值或原始非法值。
3. 按现状调用 `_search_text`。`query`、region、safesearch、backend、time range 和 `max_results` 的请求语义不变。
4. 按下方三态表处理上游空结果；任一过滤列表非空时，即使 `_search_text` 返回 `[]` 也继续执行后续成功空结果路径。
5. 若任一过滤列表非空，对上游结果逐条调用 `matches_domain_scope`：
   - 匹配输入必须与当前 URL 归一化使用相同的原始表达式 `r.get("href", r.get("link"))`：只有 `href` 键缺失才回退到 `link`；`href=None` 和 `href=""` 均不回退，启用过滤时该行被丢弃；
   - 只删除不匹配的行，保留其余行的原始相对顺序；
   - 不改写 query，不添加 `site:` 操作符，不执行补抓或放宽过滤的第二次请求。
6. 对保留结果继续执行现有 `safe_public_result_url` 和 `title/url/content` 归一化。
7. 返回现有 envelope，`total_results` 等于过滤后实际返回的行数。

启用过滤后，即使上游为空或所有结果都被过滤，也返回成功空结果：

```json
{
  "query": "original query",
  "total_results": 0,
  "results": []
}
```

空结果与失败必须保持三态，`ddg_search/AGENTS.md` 必须明确同一契约：

| 状态 | 返回行为 |
| ---- | -------- |
| `_search_text` 抛出 `DDGSearchError`（限流、超时、blocked HTML、其他 SDK 或 client 构造失败） | 保留现有结构化 `error`；即使启用过滤也不得转换为空结果 |
| 未启用过滤且上游为空 | 保留现有 `No results found` 错误 JSON |
| 启用过滤且上游为空，或结果全被过滤 | 返回上方成功空 envelope |

ddgs 的精确 `No results found.` 哨兵不属于第一态：`_search_text` 已将其映射为 `[]`，随后按是否启用过滤进入第二态或第三态；其他 SDK 异常才封装为 `DDGSearchError`。

### 5.3 数量语义

`max_results` 继续作为本次 DDG 上游请求的数量参数；本地过滤只减少本次已返回的行，不增加请求，也不保证凑满该数量。

因此：

- 返回数量可能少于 `max_results`，甚至为 0；
- 空结果只表示**本次上游结果中没有符合来源条件的行**，不证明整个搜索索引没有匹配页面；
- 不新增额外的本地切片或补抓预算；尤其不得照搬 Serper 的 `organic[:max_results]`，DDG 过滤后不再执行 `[:max_results]`；若上游本身违反数量上限，那是独立问题；
- 不增加 `dropped_results`，调用方可以直接比较本次原始结果与过滤结果的测试 fixture，但生产输出契约保持不变。

## 6. 兼容性与安全边界

- **未配置兼容**：缺省或空列表时，DDG 请求参数、错误、结果顺序、URL 清洗和 JSON 字段必须与修改前一致。
- **配置错误兼容**：此前 DDG 会忽略这些未知 extra；本变更只对显式提供且无效的配置增加显式错误，不回退为静默忽略。显式 `null` 也属于无效配置，省略和 `[]` 仍表示不启用该类限制。
- **顺序**：过滤是稳定筛选，不按域名、标题或相关性重排。
- **URL 边界**：启用任一过滤后，畸形 URL、非 HTTP(S)、带 userinfo、非法主机，以及 `.port` 无法解析或超出 `0–65535` 的结果必须被删除；未启用时不得借此改变旧行为。
- **端口兼容**：本 spec 的“非法端口”仅指访问 `urlparse(...).port` 时抛出 `ValueError`；不新增 `:0` 或 `https://example.com:/` 空端口拒绝，域名 scope 阶段保持 Serper 当前行为，后续输出处理不变。
- **SSRF 边界**：域名匹配不做 DNS 查询；现有 `safe_public_result_url` 继续负责输出 URL 的公共主机筛查。include 不是 fetch allowlist，也不保证目标内容可信。
- **模型边界**：模型不能通过工具参数修改部署级域名列表；其 query 文本也不会改变本地过滤结果。
- **回滚**：回滚到不认识这些键的旧 DDG 实现会重新静默忽略它们；如需严格来源限制，回滚前必须同时移除相关配置或暂停该工具。

## 7. 受影响文件

| 文件                                                              | 变更                                          |
| ----------------------------------------------------------------- | --------------------------------------------- |
| `backend/packages/harness/deerflow/community/search_filters.py`   | 新增共享域名规范化、列表解析和 URL scope 匹配 |
| `backend/packages/harness/pyproject.toml`                       | 声明共享助手直接使用的 `idna` 依赖                  |
| `backend/packages/harness/deerflow/community/serper/tools.py`     | 切换到共享助手；保留 provider 专有查询逻辑    |
| `backend/packages/harness/deerflow/community/ddg_search/tools.py` | 读取、校验并应用两个可选过滤列表              |
| `backend/packages/harness/deerflow/community/ddg_search/AGENTS.md` | 更新上游失败与两类空结果的三态契约            |
| `backend/tests/test_search_filters.py`                            | 新增共享纯函数边界测试                        |
| `backend/tests/test_search_filters_single_owner.py`               | 新增 DDG/Serper 共享 owner 的 AST census gate   |
| `backend/tests/test_provider_credentials_single_owner.py`         | docstring 改指 `community/search_filters.py::matches_domain_scope`；保持 gate 语义 |
| `backend/tests/test_ddg_search_tools.py`                          | 新增 DDG 配置、过滤、兼容和失败路径测试       |
| `backend/tests/test_ddg_image_search_urls.py`                      | 新增 async image/web 配置隔离测试，使用 `ainvoke` |
| `backend/tests/test_serper_domain_filters.py`                     | 零改动并验证 Serper 的现有消费者契约            |
| `backend/tests/test_serper_retries.py`                            | 零改动并隔离共享助手提取的重试回归              |
| `backend/tests/test_serper_tools.py`                                | 零改动并验证 Serper 公共入口回归              |
| `backend/tests/test_serper_endpoints.py`                            | 零改动并验证 Serper endpoint 行为回归         |
| `config.example.yaml`                                             | 为 DDG 增加注释式可选配置示例                 |
| `backend/docs/CONFIGURATION.md`                                   | 新增 `DuckDuckGo source filters` 小节及 `#duckduckgo-source-filters` anchor，记录语义、数量限制和安全边界 |
| `README.md`                                                       | 加入 DDG 来源过滤，并链接上述 CONFIGURATION anchor |
| `docs/guide/skills-and-tools.md`                                  | 与 Tavily/Serper 并列记录 DDG 语义，并链接上述 CONFIGURATION anchor |

根目录翻译版 README（`README_zh.md`、`README_ja.md`、`README_ko.md`、`README_pt.md`、`README_ru.md`、`README_fr.md`）本次明确不更新；后续翻译同步不属于本 spec 的验收范围。

## 8. 测试计划

### 8.1 共享助手

`test_search_filters.py` 是新 `search_filters.py` 的 owning module suite，不是 one-fix 文件，符合 `backend/tests/AGENTS.md` 的“grow module suites”规则；不得把共享助手测试塞入 Serper suite 来规避新文件。

- 大小写、末尾点、Unicode/Punycode 归一化及归一化后去重。
- 精确主机、单层/多层子域、相似后缀欺骗和 exclude 优先。
- 任何非列表值（数字、布尔、`null`、字符串、映射）、超过 10 项、scheme/path/port/wildcard/userinfo/IP/单标签及非法 IDNA。
- 恰好 10 项（包括重复项）必须接受；11 项必须拒绝，即使去重后不超过 10 项，证明上限按去重前计算。
- 畸形 URL、非 HTTP(S)、userinfo、反斜杠、控制字符和混淆 IPv4；无法解析或超出范围的端口必须删除，`:0` 与空端口在域名 scope 阶段保持 Serper 当前行为。
- 所有校验错误只包含字段名和通用原因，不回显原始域名值。

`test_search_filters_single_owner.py` 在最终变更中执行 single-owner source-pattern gate；运行时行为语义仍由 `test_ddg_search_tools.py` 和 `test_serper_domain_filters.py` 证明：

- 定义 `SHARED_OWNER_PROVIDERS = {"ddg_search", "serper"}`。两个 provider 的 `tools.py` 必须能解析到对 `deerflow.community.search_filters` 的 import；允许 `Import` / `ImportFrom`、直接函数 import、module import 及 `as` alias，不强制某一种写法。
- 从共享 import 建立 module/function alias 映射，再检查解析后的 `domain_list` 和 `matches_domain_scope` 引用均存在；引用可以是 `Name` 或 `Attribute`。两次显式调用、generator、函数 alias 和 `search_filters.domain_list(...)` 都是合法形态，不得断言调用次数或固定 AST 调用形状。
- `include_domains` 和 `exclude_domains` 只要求作为字符串常量出现在 module AST 中，不绑定其调用位置或出现次数。
- census 只使用 `COMMUNITY_ROOT.glob("*/tools.py")`，不得改成 `rglob("*.py")`，避免把 `community/aio_sandbox/network_proxy.py` 的独立 IDNA 归一化误报为搜索过滤副本。
- 对 census 覆盖的 provider，禁止本地定义或以非共享 owner 来源重绑 `normalize_domain`、`domain_list`、`matches_domain_scope`、`_normalize_domain`、`_domain_list`、`_matches_domain_scope`、`_decode_ipv4`；解析到共享 owner 的 import alias 不算本地副本。
- 该 gate 只覆盖 `*/tools.py` 的源码形态，不证明 `community/<provider>/helpers.py` 或任意动态代码没有副本；不得把它描述成 repo-wide 语义证明。

### 8.2 DDG 行为

- 缺省与 `[]` 两种配置下，`_search_text` 参数及成功 JSON 与现状一致。
- 未配置时，畸形 URL 行仍按现有逻辑保留并清洗；启用过滤后同类行被删除。
- include/exclude 组合、精确主机、子域、IDNA 和排除优先通过完整 `web_search_tool.invoke` 路径验证。
- 过滤路径分别覆盖：只有 `link` 时正常回退并参与匹配；`href=None, link=<合法 URL>` 和 `href="", link=<合法 URL>` 均不得回退到 `link`，两行都必须被丢弃。
- 非法配置在 `_search_text` 之前失败；断言未调用搜索，caplog 恰好包含一条 `ERROR`，`record.name == "deerflow.community.ddg_search.tools"`，且日志不包含 query/域名值/非法原值。
- 同一失败路径中，`result["error"]` 不含 query、任何已配置域名值或原始非法值；仅顶层 `query` 字段保留原始 query。
- 上游结果全部排除及上游空结果在启用过滤时均返回 `total_results: 0`；未启用过滤的空结果错误不变。
- 启用过滤时，注入 `_search_text` 抛出 `DDGSearchError`，工具仍返回结构化 `error`，不得被成功空结果吞掉；测试必须断言失败注入确实触发，不得用工具不捕获的 `RuntimeError` 代替该路径。
- `max_results` 原样传给上游且只调用一次；过滤后不补抓、不改 query、不重排。
- fixture 返回多于 `max_results` 且全部匹配的行时必须全部保留，证明 DDG 没有新增 `[:max_results]` 截断。
- 保留结果的 `content` 字段和 envelope 不变，模型工具 schema 不新增参数。
- 在 `backend/tests/test_ddg_image_search_urls.py` 新增 `@pytest.mark.asyncio` 隔离用例，patch 现有的 `tools._search_images`，并通过 `await tools.image_search_tool.ainvoke(...)` 调用真实 `community/image_search/tools.py::image_search_tool`。fake `get_tool_config(name)` 必须按 `web_search` / `image_search` 返回不同配置，并断言 image SDK 请求和结果不受 web 过滤配置影响。
- 离线 fixture 至少保留一条符合 `ddgs` 9.14.1 `text()` 真实形态的直连 HTTPS URL，不只用 `//duckduckgo.com/l/?uddg=` 包装样例。
- 实际工具入口 smoke：用受控 `_search_text` fixture 调用真实 `web_search_tool.invoke`，观察过滤前后 JSON；不使用动态互联网结果作为 CI 断言。

### 8.3 Serper 回归

共享助手提取提交中，当前仓库的 `test_serper_tools.py`、`test_serper_endpoints.py`、`test_serper_domain_filters.py`、`test_serper_retries.py` 必须全部零改动通过；完整变更继续验证：

- Google `site:` 查询组合及 500 字符边界；
- 本地过滤不能被 query 操作符绕过；
- provider 错误、空结果、time range 和 image search 隔离；
- 未配置时的 legacy 行为不变。

### 8.4 命令

实现前先运行 `make test` 和 `make test-blocking-io` 记录基线；实现后运行以下聚焦测试和完整检查：

```bash
cd backend
uv run pytest \
  tests/test_search_filters.py \
  tests/test_search_filters_single_owner.py \
  tests/test_ddg_search_tools.py \
  tests/test_ddg_image_search_urls.py \
  tests/test_provider_credentials_single_owner.py \
  tests/test_serper_tools.py \
  tests/test_serper_endpoints.py \
  tests/test_serper_domain_filters.py \
  tests/test_serper_retries.py
make lint
make test
make test-blocking-io
```

## 9. 验收清单

- [x] DDG 支持两个可选部署级域名列表，语义与文档一致。
- [x] `test_search_filters_single_owner.py` 的 AST census 通过：DDG 和 Serper 都委托共享 owner，census 中不存在第二套域名匹配实现。
- [x] 本次未修改 `url_safety`；共享 `_decode_ipv4` 副本与 `_decode_result_ipv4` 的同步关系已注明。
- [x] 未配置或空列表的 DDG 行为逐字节兼容。
- [x] DDG 三态均有行为验证：上游失败返回 `error`；未过滤的上游空结果保持 `No results found`；启用过滤后的上游空结果或全排除返回成功空 envelope。
- [x] 过滤稳定、排除优先、无补抓，`total_results` 为过滤后数量；DDG 不做额外 `[:max_results]` 截断。
- [x] 无效配置在搜索前失败；日志和 `error` 值均不泄露 query 或域名值，顶层 `query` 字段仍保留原始 query。
- [x] DDG envelope、结果字段和模型工具 schema 未改变。
- [x] Serper 查询改写、重试、错误和 image search 行为无回归。
- [x] image/web 配置隔离位于 `test_ddg_image_search_urls.py`，通过 async `ainvoke` 执行，并已纳入聚焦命令。
- [x] 示例配置、根目录 README、使用指南、配置文档和 DDG provider 契约均已更新；README/guide 链接 `#duckduckgo-source-filters`，翻译版 README 的不更新范围明确。
- [x] commit 1 包含共享 helper、其 owning suite 和 Serper switch，当前四个 Serper 测试文件全部零改动通过；commit 2 才加入 DDG 行为和双消费者 single-owner gate。
- [x] `test_provider_credentials_single_owner.py` 的引用已更新且 gate 通过，共享 userinfo 分支仍返回 `False` 而非抛出异常。
- [x] 聚焦测试为 `676 passed`，`make lint` 通过，`make test-blocking-io` 在改动前后均为 `504 passed, 1 skipped`。
- [ ] 完整 `make test` 全绿。同一父提交的改动前基线与本分支改动后均只复现以下 4 项搜索路径外的环境/SDK 失败；在 CI 或环境修复前，本项保持未完成：
  - `test_managed_provider_presets.py::test_probe_and_chat_share_real_sdk_protocol_and_auth[anthropic]`：SDK 发送了测试未预期的 authorization header。
  - `test_bump_version_lockfile_sync.py::test_bump_version_refuses_to_run_without_uv`：测试 setup 找不到 `awk`。
  - `test_verify_versions_lockfile.py::test_gate_refuses_to_pass_without_uv`：测试 setup 找不到 `awk`。
  - `test_lark_broker.py::test_shim_fails_loudly_when_broker_unreachable`：本地 broker 返回 HTTP 502，而非预期的 “broker unreachable”。

## 10. 明确不做

- 不实现 `min_relevance`、LLM rerank、CJK bigram 或默认排序调整。
- 不实现 `dedupe_by_domain`，不引入 public suffix/PSL 依赖。
- 不统一 17 个 provider 的 envelope，不重命名 `content` / `snippet`。
- 不新增 `provider`、`dropped_results` 或过滤统计字段。
- 不为 DDG 改写 `site:` 查询，不做额外请求或结果补满。
- 不修改 Tavily、Brave、DeepSeek 或其他 provider。
- 不把域名过滤扩展为 `web_fetch`、浏览器或重定向的访问控制。
- 不修改前端 trace；它由独立 spec 和工作树负责。
