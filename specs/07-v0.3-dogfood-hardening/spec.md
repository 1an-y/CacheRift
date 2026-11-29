# Feature Spec: v0.3 真实链路加固、DeepSeek 升格与语料脱敏门禁

> 本迭代严格遵守 [specs/00-constitution.md](../00-constitution.md) 的证据诚实、口径不可变性、核心零第三方依赖与默认零正文红线。所有改动均有 v0.2.0 真实狗食取证支撑；缺少真实抓包佐证的能力一律延后。

## 实测背景（来自 v0.2.0 自用链路取证）

1. **链路 B（`@deepseek-ai/dsh` headless → `cacherift proxy` → `https://api.deepseek.com`，已归档脱敏抓包 [tests/fixtures/captured/deepseek_chat_dsh_sse_multiturn.jsonl](../../tests/fixtures/captured/deepseek_chat_dsh_sse_multiturn.jsonl)）**：
   - `dsh` 默认 `deepseek-official` 路由实际走 `POST /chat/completions`（`deepseek_chat`、`deepseek-v4-flash`），携带 `stream=true`、`stream_options={"include_usage": true}`、顶层 `thinking={"type":"enabled"|"disabled"}` 与 `reasoning_effort`，第 2/3 轮重放 assistant 工具调用时携带 `reasoning_content`。
   - 并发标题生成（`171` tokens）先于主会话 Turn 1（`8772` tokens）落盘，`history_continuation` 血缘未串线；Turn 2/3 分别命中 `8832`（`138×64`）与 `9600`（`150×64`）tokens，末帧自带自洽的 `prompt_cache_hit_tokens` + `prompt_cache_miss_tokens`（与 `prompt_tokens_details.cached_tokens` 一致）及 `completion_tokens_details.reasoning_tokens`。
   - 暴露三处缺陷/缺口：
     1) 第 2 轮（`...-00003`）实际收齐 39 个 SSE 帧（含倒数第 2 帧完整 `usage` 与末帧 `{"data":"[DONE]"}`），但客户端解析到 `[DONE]` 后早于上游 TCP EOF 关闭连接，导致 `ProxyApp` 误标 `outcome="client_disconnected"` 与 `response_complete=False`，将一次 92.3% 缓存命中判成 `UsageState.MISSING`；
     2) `ProxyApp._response_id()` 未读取 Chat Completions / DeepSeek SSE chunk 顶层 `id`，导致 `response_id` 全为 `None`；
     3) `OpenAIChatAdapter` / `DeepSeekChatAdapter` 未将顶层 `thinking` 纳入 `CacheConfigFingerprint`。
2. **链路 A（Codex `v0.171.0` → `cacherift proxy` → 本地 Magpie `http://127.0.0.1:3425`，单条限流请求）**：
   - 暴露两项真实客户端形态事实：
     1) Codex 发送带网关前缀的模型名 `codex/gpt-6.2-sol`，未命中 `default_capabilities.toml` 的 `gpt-6.2*`，回退成 `support_level="unknown"`；
     2) Codex 请求将内置补充工具放在 `$.input[0]`（`{"type":"additional_tools","role":"developer","id":...,"tools":[...]}`）而非顶层 `$.tools`，当前 `OpenAIResponsesAdapter` 仅将其视为单个整块单元，无法定位 `$.input[0].tools[j]` 级重排或尾部前插入。

---

## 范围界定

### 本期交付（四项）

1. **`proxy` 流式终结判定与 `response_id` 修复**：客户端在收到协议终止帧（如 `[DONE]`、`response.completed`、`message_stop`）之后、上游 EOF 之前断开连接时不再误标 `response_complete=False`；补齐 Chat Completions / DeepSeek SSE 顶层 `event.id` 提取。同步更新 `specs/03-v0.2a-capture-proxy/spec.md` 第 5–6 条注记。
2. **`deepseek_chat` 纳入 `$.thinking` 指纹并评估升格为 `full`**：新增 `$.thinking` 配置指纹追踪，依据 DeepSeek KV 缓存文档与链路 B 实测（64-token 块粒度、工具 + 消息全前缀自动缓存）将 `deepseek_chat` 升格为 `support_level = "full"`（`min_cache_tokens = 64`、`ttl_seconds_hint = None`、`unit_order = ["tools", "messages"]`）。
3. **`openai_responses` Codex `additional_tools` 只读拆解与显式模型能力别名**：拆解 `$.input[*].type == "additional_tools"` 为工具级只读诊断单元；为网关前缀模型名提供**显式 opt-in** 能力别名（`--capability-alias SRC=DST` 与配置表 `[models.capability_aliases]`），默认零静默去前缀且绝不借用官方价表。
4. **`tests/fixtures/captured/` 语料治理与全目录脱敏门禁**：引入 `manifest.toml` 元信息清单与纯标准库全目录脱敏门禁测试（纳入 `core-only` 隔离自检与 `scripts/verify_install.py`）。

### 本期不做（显式防膨胀清单）

- **DeepSeek Responses 路径（`/v1/responses`）**：实测 `@deepseek-ai/dsh` 走 `/chat/completions`，缺真实抓包佐证，延后；
- **Codex `$.input[*].tools` 的 `repair` 自动改写**：链路 A 仅获 1 条单轮限流请求，缺少成功多轮命中对比，仅做只读诊断拆解，延后；
- **网关前缀模型名的自动静默去前缀、自动借用官方价表或外部价表导入**：防止第三方中转按官方费率误算成本或绕过 `probe` 预算熔断；
- **`cacherift proxy` WebSocket（`ws://`/`wss://`）转发**：维持 HTTP/SSE 范围；
- **`openai_chat`、`gemini_generate_content` 升格为 `full`**：尚无真实多轮抓包，保持 `usage_only`；
- **`pytest` 插件多轮轨迹断言扩展、跨会话 `diff` 命令、自动脱敏 `redact` 子命令、任何新第三方运行时依赖**。

---

## 核心行为规格

### 1. `proxy` 流式终结判定与 `response_id` 提取

> 涉及 `src/cacherift/proxy/app.py`，同步在 `specs/03-v0.2a-capture-proxy/spec.md` 补充后记。

1. **协议终止帧优先于客户端早断（D1）**：
   - 当响应为 SSE（`accumulator is not None`）、`response.is_success` 为真、`accumulator.terminal_seen` 为真且 `not accumulator.error_seen` 时，即使 `_pump()` 因客户端先收到 `[DONE]` / `response.completed` / `message_stop` 后立即关闭 socket 而返回 `outcome == "client_disconnected"`，`CaptureRecord.response_complete` **必须记为 `True`**。
   - 上述情形下，代理**不得**向 `stderr` 打印误导性的 `client disconnected mid-response; upstream stream closed, ... recorded as incomplete`。
   - 原有 `outcome == "completed"` 下的收尾逻辑不变：仅在 `outcome == "completed"` 时发送最终空 `more_body=False` 帧；若客户端已断连则不再尝试写客户端 socket。
2. **严格保守边界（D1 负向约束）**：
   - 以下任意情况 `response_complete` 仍**必须为 `False`**：
     - `not response.is_success`（4xx/5xx）；
     - `outcome == "upstream_error"`（上游传输中断）；
     - `accumulator.error_seen` 为真（存在 `error` 帧或带 `error` 对象的帧）；
     - `not accumulator.terminal_seen`（未收到协议终止帧即断连；注意 `gemini_generate_content` 在 `_EOF_TERMINATED` 中没有终止帧哨兵，故只要 `outcome == "client_disconnected"` 且无哨兵，仍记为 `False`）。
   - `accumulator.terminal_seen` 为真但 `outcome == "client_disconnected"` 之前未收齐完整响应体？不可能：只有 `SSEAccumulator._append()` 完整解析出终止帧事件后，`terminal_seen` 才置 `True`。
   - **离线与实时边界**：离线 `analyze` 必须保持证据诚实，绝不对已落盘且显式标记 `response_complete=False` 的历史记录（例如 `tests/fixtures/captured/deepseek_chat_dsh_sse_multiturn.jsonl` 中的 `00003`）私自覆写为完整；`D1` 通过将同等 `[DONE]` 后早断 SSE 字节流输入 `ProxyApp` 验证新版正确落盘为 `response_complete=True`。
3. **SSE 顶层 `event.id` 回退提取（D2）**：
   - `_response_id(response_body)` 在处理 `events` 列表时保持原有优先顺序：先找 `event["response"]["id"]`（OpenAI Responses）与 `event["message"]["id"]`（Anthropic Messages）；若均未命中，回退取首个非空字符串 `event.get("id")`（覆盖 Chat Completions 与 DeepSeek SSE chunk 顶层 `id`）。

---

### 2. `deepseek_chat` 顶层 `thinking` 指纹与 `full` 升格评估

> 涉及 `src/cacherift/dialects/deepseek_chat.py`、`src/cacherift/capabilities/tables/default_capabilities.toml`。

1. **评估结论（升格为 `full`，仅限 `deepseek_chat`）**：
   - **充分依据**：
     1) 官方文档（`https://api-docs.deepseek.com/guides/kv_cache`）与链路 B 真实抓包双印证：DeepSeek Chat Completions 按固定顺序（`tools` → `messages`）从第 0 token 起做精确字节前缀匹配，缓存粒度为 **64 tokens**（链路 B 实测命中 `8832 = 138 × 64`、`9600 = 150 × 64`）；
     2) 实测抓包已证实流式 `stream_options.include_usage=True` 返回完整自洽的 `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` 与 `completion_tokens_details.reasoning_tokens`；
     3) 无真实抓包的 DeepSeek Responses 路径不在此列，显式延后。
2. **`$.thinking` 配置指纹（D3）**：
   - `DeepSeekChatAdapter.extract_ordered_units(record, capability)` 复用 `OpenAIChatAdapter` 的 `tools`、`messages` 单元提取与基础指纹，并**额外**检查请求体顶层 `"thinking"`：
     - 当 `"thinking"` 存在于 `parsed_body` 且不为 `None` 时，追加 `("$.thinking", "thinking", freeze_json(body["thinking"]))` 到 `CacheConfigFingerprint.cache_params`；
     - 由既有 `_compare_configs()` 自动产出 `ChangeKind.CONFIG_CHANGED`、精确路径 `$.thinking`、以及 `WIRE_RAW` `ByteSpan`（当存在 `captured_body_bytes` 时）。
     - 从缺失变为 `{"type": "enabled"}`、从 `{"type": "disabled"}` 变为 `{"type": "enabled"}`、或对象键序改变，均必须触发 `CONFIG_CHANGED(json_path="$.thinking")`。
   - `OpenAIChatAdapter` 保持不变，避免把 DeepSeek 专有字段污染通用 `openai_chat`。
3. **能力表升格（D4）**：
   - `default_capabilities.toml` 中 `(dialect="deepseek_chat", provider="deepseek", model_pattern="deepseek-*", gateway_profile="*")` 更新为：
     - `support_level = "full"`
     - `min_cache_tokens = 64`
     - `ttl_semantics = "automatic_disk_kv_cache"`
     - **不设置 `ttl_seconds_hint`**（保持 `None`，严禁编造固定 TTL 秒数，遵守宪章 §1「未知不得回退魔数」；`possible_ttl_expiry` 不会在无依据时误报）
     - `prefix_order_note = "tools -> messages (64-token automatic disk KV cache; replay assistant history intact)"`
     - `unit_order = ["tools", "messages"]`
4. **`repair` 安全边界（D4）**：
   - 升格为 `full` 后，`repair` 仅允许既有白名单中的 `stabilize_tool_array_order` 与 `canonicalize_tool_key_order`（`rules.py` 已支持 `tool.function.name`）；
   - `messages[*].reasoning_content` 变动（或删除）由诊断器如实报 `MUTATED_EXISTING`，`repair` 绝不生成或重写任何 `reasoning_content` / 对话正文。

---

### 3. `openai_responses` Codex `additional_tools` 拆解与网关前缀模型名显式别名

> 涉及 `src/cacherift/dialects/openai_responses.py`、`src/cacherift/capabilities/registry.py`、`src/cacherift/core/models.py`（仅非破坏性可选字段/元数据）、`src/cacherift/cli.py`、`src/cacherift/check/cli.py`、`src/cacherift/repair/cli.py`。

1. **`$.input[*].type == "additional_tools"` 只读诊断拆解（D5）**：
   - 在 `_collect_responses_input()` 中，当元素 `input[i]` 为 `Mapping`、且 `input[i].get("type") == "additional_tools"`、且 `input[i].get("tools")` 为非字符串 `Sequence` 且非空时：
     - 先生成 1 个轻量元数据单元覆盖该 item 除 `"tools"` 外的标量/控制字段（`unit_id = f"input[{i}]:additional_tools_meta"`、`json_path = f"$.input[{i}]"`、`display_role = DisplayRole.TOOLS`，投影对象为去掉 `"tools"` 键后的有序映射、`wire_span` 取 `None` 或仅当字段变更时通过 `PROJECTED` 比较），确保 `role` / `id` / `type` 变动不静默丢失；
     - 再按索引 `j` 展开 `input[i]["tools"]` 中每个工具为独立 `OrderedUnit`：
       - `unit_id = unique_tool_unit_id(name, j, seen_names)`（`seen_names` 与顶层 `tools` 共享去重计数器，防止同名碰撞）；
       - `json_path = f"$.input[{i}].tools[{j}]"`；
       - `display_role = DisplayRole.TOOLS`；
       - 绑定精确 `WIRE_RAW` span（`scan_json_spans()` 对嵌套列表 `$.input[0].tools[j]` 已有原生路径扫描支持，无需改扫描器）；
     - 若 `input[i].get("tools")` 缺失、非列表或为空列表，则保持单单元 `json_path = f"$.input[{i}]"`，将其 `display_role` 设为 `DisplayRole.TOOLS`。
   - **修复引擎隔离**：`repair/rules.py` 的 `_tools()` 仍只读取顶层 `$.tools`，不触碰 `$.input[*].tools`（写改写留待多轮 Codex 真实命中抓包后再评估）。
2. **网关前缀模型名显式 opt-in 能力别名（D6）**：
   - **默认行为不变**：未经显式配置时，`codex/gpt-6.2-sol`、`surplus/gpt-6.1-sol` 等带前缀模型名在 `CapabilityRegistry.lookup()` 仍返回 `support_level = "unknown"`，在 `PricingTable.lookup()` 仍返回 `None`；**严禁自动截断 `/` 前缀猜模型**。
   - **单一显式别名机制（纯标准库 `tomllib` + CLI 参数）**：
     - 配置文件支持：沿用现有 `cacherift.toml`（表 `[models.capability_aliases]`）与 `pyproject.toml`（表 `[tool.cacherift.models.capability_aliases]`）的发现顺序；键值均为非空字符串，表示 `原始模型名 -> 能力表查找目标名`（例如 `"codex/gpt-6.2-sol" = "gpt-6.2-sol"`，精确匹配，不支持隐式通配）。
     - CLI 参数支持：为 `analyze`、`check`、`repair` 增加可重复参数 `--capability-alias SRC=DST`（CLI 覆盖配置文件同名 `SRC`）。格式非法（不含 `=`、或 `SRC`/`DST` 任一去空白后为空）时，向 `stderr` 输出单行错误并退出 `2`（`EXIT_CONFIG`）。
     - **单跳约束（严禁递归）**：`--capability-alias SRC=DST` 与 `[models.capability_aliases]` 仅执行单跳查表（`aliases.get(model)`），绝不沿 `A -> B -> C` 递归解析。
     - **目标严格校验（不静默回退 `unknown`）**：若 `DST` 未命中任何已登记能力条目（启动时全局无匹配规则，或命中的记录在 `(dialect, provider, DST, gateway_profile)` 下查得 `support_level == "unknown"`），直接以配置错误退出码 `2`（`EXIT_CONFIG`）并打印单行 `stderr` 报错，严禁静默退回 `unknown`。
     - 库调用层面在 `DiagnosisSession` / `analyze_records(..., capability_aliases=...)` 直接接收只读 `Mapping[str, str]` 并执行同样的单跳与严格校验。
   - **严格解耦与可审计红线**：
     - `CaptureRecord.identity.model` 与 `TurnDiagnosis.identity.model` **必须保持原始采集值**（例如 `"codex/gpt-6.2-sol"`），不得覆写；
     - 别名**仅用于 `CapabilityRegistry.lookup()`**，**严禁用于 `PricingTable.lookup()`**（`cost_estimate` 仍按原始 `identity.model` 查找，保持 `None`），也**不得传入 `probe`**（防止预算估算借用官方费率）；
     - **可审计输出**：命中别名时，在 `CapabilityInfo.resolved_model_alias`（JSON 输出）、`analyze` 表格（`SRC -> DST`）以及 `check`/`repair` 的 JSON/表格输出中显式标注实际映射目标，不泄露正文。

---

### 4. `tests/fixtures/captured/` 语料治理与脱敏门禁契约

> 涉及 `tests/fixtures/captured/manifest.toml`、`tests/test_captured_fixtures_gate.py`、`scripts/verify_install.py`。

1. **`tests/fixtures/captured/manifest.toml` 元信息清单（纯标准库 `tomllib` 读取）**：
   - 目录内每一个 `*.jsonl` 必须在 `[[fixtures]]` 中登记且仅登记一条记录，包含字段：
     - `file`：文件名（仅单段 basename，不得含 `/` 或 `..`）；
     - `provenance`：`live_proxy` | `live_probe` | `bootstrap_example`；
     - `captured_date`：`YYYY-MM-DD`；
     - `dialect`：方言名（与文件内记录一致）；
     - `transport`：`sse` | `json`；
     - `redaction_mode`：`unmodified_wire` | `structural_placeholder` | `sanitized_example`；
     - `redaction_note`：非空中文或英文脱敏说明。
   - **增量铁律**：`provenance == "bootstrap_example"` **仅允许**既有 v0.1 存量文件 `openai_responses_turns.jsonl` 与 `anthropic_messages_turns.jsonl`；任何新入库文件若标为 `bootstrap_example` 直接判定门禁失败，确保今后 `captured/` 只沉淀真实抓包。
2. **全目录脱敏与可执行门禁（`tests/test_captured_fixtures_gate.py`，D7）**：
   - **不依赖可选包（`httpx` / `uvicorn`）**，保证在 `core-only` CI 隔离环境下必跑。
   - 对每个已登记文件强制执行以下门禁断言：
     1) 清单与磁盘 `*.jsonl` 集合完全一致（无漏登、无幽灵条目）；
     2) 原始文本禁止匹配以下敏感模式：
        - 本机用户目录或临时抓包路径（`/home/`、`/Users/`、`C:\Users\`、`/root/`、`/tmp/cacherift-dogfood`）；
        - 邮箱格式（`[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}`）；
        - 明文密钥或令牌（`sk-[A-Za-z0-9]{6,}`、非 `[REDACTED]` 的 `Bearer `、JWT `eyJ[A-Za-z0-9_-]{8,}`）；
     3) 逐行 JSON 解析校验：
        - 所有 `is_sensitive_header()` 命中的 `request_headers` 值必须严格等于 `"[REDACTED]"`；
        - 禁止出现未脱敏客户端会话/遥测/组织头：`x-deepseek-harness-*`、`x-codex-*`、`session-id`、`thread-id`、`x-client-request-id`、`x-openai-organization`、`x-openai-project`、`anthropic-organization-id`；
        - `identity.endpoint_path` 不得包含 `?` 或 `#`；
        - `load_capture_records()` + `DiagnosisSession().diagnose_all()` + `main(["check", ...])` 均可无异常执行，且 `cacherift analyze --format json` 默认输出所有 `before_snippet` / `after_snippet` 均为 `None`。
   - **提供可复用纯验证函数 + 6 类负向单元测试**（D7）：构造包含上述 6 类违规的内存/临时样本，验证门禁函数精准拒绝，防止门禁自身空转。
   - **同步安装自检**：`scripts/verify_install.py` 的 `CAPTURED_FIXTURES` 改为读取 `manifest.toml`（或与当前 4 个 `captured/*.jsonl` 同步），保证发布前孤立环境检查覆盖全部真实语料。

---

## 测试接缝

| 接缝 | 位置 | 验证目标 |
|---|---|---|
| J1（ASGI 流式终结） | `ProxyApp` + 真实受控 ASGI `receive`/`send` 断开时序模拟 | `[DONE]` / `response.completed` / `message_stop` 到达后客户端早断不误标不完整；真中断与 Gemini EOF 仍标 `False` |
| J2（方言内核） | `DeepSeekChatAdapter` + `OpenAIResponsesAdapter` + `CapabilityRegistry` | `$.thinking` 指纹、`deepseek_chat` `full` 诊断、Codex `additional_tools` 拆解、显式能力别名与价表隔离 |
| J3（语料门禁） | `tests/test_captured_fixtures_gate.py` + `scripts/verify_install.py` | `captured/` 全量正向通过（含 `core-only` 环境）与 6 类违规样本负向拦截 |

---

## 强制验收矩阵（Counterexamples D1–D7）

- **D1（`[DONE]` 后客户端早断 vs 真断流，含离线边界）**：
  - 模拟 `deepseek_chat` / `openai_chat` SSE 响应在发出含 `usage` 帧及 `data: [DONE]` 后，上游尚未发送 TCP EOF 前客户端立即触发 `http.disconnect` → 代理不输出 `recorded as incomplete` 错误日志，落盘 `response_complete=True`，`analyze` 产出 `UsageState.COMPLETE` 且保留精确 `prompt_cache_hit_tokens`；
  - 对照组 1：未收到 `[DONE]` 即触发 `http.disconnect` → `response_complete=False`、`UsageState.MISSING`；
  - 对照组 2：`gemini_generate_content` 在客户端早断 → 因无终止哨兵，仍记 `response_complete=False`、`UsageState.MISSING`；
  - 对照组 3（离线边界）：`deepseek_chat_dsh_sse_multiturn.jsonl` 中显式落盘为 `response_complete=False` 的 `00003` 记录，离线 `analyze` 保持 `UsageState.MISSING`，绝不私自覆写。
- **D2（SSE 顶层 `event.id` 提取）**：
  - Chat / DeepSeek SSE chunk 含顶层 `"id": "chatcmpl-xyz"` → `CaptureRecord.response_id == "chatcmpl-xyz"`；
  - OpenAI Responses `response.completed` 同时出现顶层/嵌套 `id` 时仍优先取 `event.response.id`。
- **D3（`deepseek_chat` `$.thinking` 切换检测）**：
  - Turn 1 无 `thinking`（或 `{"type":"disabled"}`）、Turn 2 为 `{"type":"enabled"}`（含 `raw_body_utf8`）→ `analyze` 报 `CONFIG_CHANGED`，`json_path == "$.thinking"` 且携带有效 `WIRE_RAW` `ByteSpan`。
- **D4（`deepseek_chat` `full` 升格与 `repair` 安全边界）**：
  - `CapabilityRegistry.load_default().lookup("deepseek_chat", "deepseek", "deepseek-v4-flash")` 返回 `support_level == "full"`、`min_cache_tokens == 64`、`ttl_seconds_hint is None`；
  - 在真实脱敏抓包 `deepseek_chat_dsh_sse_multiturn.jsonl` 上，`min_cache_tokens=64` 正确生效且因 `ttl_seconds_hint is None` 不误报 `possible_ttl_expiry`；
  - 工具顺序打乱 + 历史 `reasoning_content` 篡改同场测试：`repair` 仅重排顶层 `$.tools`、绝不触碰 `reasoning_content`。
- **D5（Codex `additional_tools` 只读拆解）**：
  - `$.input[0]` 为 `{"type":"additional_tools","role":"developer","tools":[A, B]}`，子轮在 `$.input[0].tools` 重排或末尾插入新工具 `C` → 精确报 `REORDERED_EXISTING` / `INSERTED_BEFORE_TAIL`，`json_path` 为 `$.input[0].tools[...]` 且带 `WIRE_RAW` span、`display_role == DisplayRole.TOOLS`；
  - `repair` 对同一输入绝不越界改写 `$.input[0].tools`。
- **D6（网关前缀模型名显式能力别名）**：
  - 默认无配置时 `codex/gpt-6.2-sol` 保持 `support_level == "unknown"`、`resolved_model_alias is None`、`cost_estimate is None`；
  - 传入 `--capability-alias codex/gpt-6.2-sol=gpt-6.2-sol`（或配置 `[models.capability_aliases]`）后：`CapabilityInfo` 命中 `gpt-6.2*`（`support_level == "full"`、`unit_order == ("tools", "input", "instructions")`、`resolved_model_alias == "gpt-6.2-sol"`），`CaptureRecord.identity.model` 仍为 `"codex/gpt-6.2-sol"`，`cost_estimate` 仍为 `None`，输出显式标注实际映射目标；
  - 单跳验证：`A=B` 与 `B=C` 并存时仅解析单跳到 `B`（不递归到 `C`）；
  - 传非法格式 `--capability-alias badformat`、未登记目标 `DST` 或当前 `(dialect, provider)` 命不中任何非 `unknown` 条目的 `DST`，均返回退出码 `2` 并单行报错，不静默退回 `unknown`。
- **D7（`tests/fixtures/captured/` 脱敏门禁正反向）**：
  - 目录内 4 个抓包文件 + `manifest.toml` 正向全绿（在 `core-only` 隔离环境下通过）；
  - 6 类负向违规样本（漏登文件、`/home/` 路径、邮箱、`sk-` 令牌、非 `[REDACTED]` 鉴权头、`x-codex-*`/`x-deepseek-harness-*` 会话头与 `?key=` query）全部被门禁精准拦截。
