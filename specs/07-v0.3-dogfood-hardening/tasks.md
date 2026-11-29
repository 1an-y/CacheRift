# v0.3 Tasks（按顺序逐片推进，每片先 Red 后 Green）

> 执行顺序严格遵守 `AGENTS.md`：每完成一片先补齐失败测试（Red），再写最小实现至全绿（Green），跑通该片验收命令后再勾选并进入下一片。

- [x] **T1 `proxy` 流式终结判定修复与 SSE `event.id` 提取（D1 + D2）**
  - Red：在 `tests/test_proxy.py` 新增 D1（`[DONE]` / `response.completed` 后客户端立即断连不误标不完整；未见终止帧早断及 Gemini EOF 早断仍标 `False`；离线 `analyze` 对 `deepseek_chat_dsh_sse_multiturn.jsonl` `00003` 保持诚实不覆写）与 D2（Chat / DeepSeek SSE chunk 顶层 `id` 写入 `response_id`）失败测试。
  - Green：修改 `src/cacherift/proxy/app.py` 的 `response_complete` 判定条件与 `_response_id()`；同步更新 `specs/03-v0.2a-capture-proxy/spec.md` 第 5–6 条注记。
  - 验收：`.venv/bin/pytest tests/test_proxy.py -q`

- [x] **T2 `deepseek_chat` 纳入 `$.thinking` 指纹与 `full` 升格（D3 + D4）**
  - Red：在 `tests/test_dialects.py` 与 `tests/test_repair.py` 新增 D3（`$.thinking` 变动产出 `CONFIG_CHANGED` + `WIRE_RAW` span）与 D4（`support_level=="full"`、`min_cache_tokens==64`、`ttl_seconds_hint is None`、`repair` 仅修顶层 `$.tools` 不改 `reasoning_content`）失败测试。
  - Green：修改 `src/cacherift/dialects/deepseek_chat.py` 覆写 `extract_ordered_units()` 追加 `$.thinking` 指纹；更新 `src/cacherift/capabilities/tables/default_capabilities.toml` 中 `deepseek_chat` 条目；核对 `tests/test_dialects.py` 中依赖旧 `usage_only` 状态的断言并按规范更新。
  - 验收：`.venv/bin/pytest tests/test_dialects.py tests/test_repair.py -q`

- [x] **T3 `openai_responses` Codex `additional_tools` 只读诊断拆解（D5）**
  - Red：在 `tests/test_dialects.py` 与 `tests/test_repair.py` 新增 D5（`$.input[0].type=="additional_tools"` 拆解出 `$.input[0].tools[j]` `DisplayRole.TOOLS` 单元、捕获 `REORDERED_EXISTING` / `INSERTED_BEFORE_TAIL` + `WIRE_RAW` span、以及 `repair` 不越界改写 `$.input[0].tools`）失败测试。
  - Green：修改 `src/cacherift/dialects/openai_responses.py` 的 `_collect_responses_input()` 实现只读拆解。
  - 验收：`.venv/bin/pytest tests/test_dialects.py tests/test_repair.py -q`

- [x] **T4 网关前缀模型名显式能力别名解析（D6）**
  - Red：在 `tests/test_dialects.py`、 `tests/test_check.py` 与 `tests/test_cli_dispatch.py` 新增 D6（默认 `codex/gpt-6.2-sol` 为 `unknown` 且 `cost_estimate=None`；单跳 `--capability-alias` 与 `[models.capability_aliases]` / `[tool.cacherift.models.capability_aliases]` 命中能力表且显式输出映射目标、保留原 `identity.model`、不触发官方价表计费；非法格式或 `DST` 未命中任何已登记能力返回退出码 `2`）失败测试。
  - Green：实现单跳别名配置加载、目标严格校验与 CLI 参数解析，接入 `analyze` / `check` / `repair` 路径；严禁对 `PricingTable` 或 `probe` 生效。
  - 验收：`.venv/bin/pytest tests/test_dialects.py tests/test_check.py tests/test_cli_dispatch.py -q`

- [x] **T5 `tests/fixtures/captured/` 语料清单与全目录脱敏门禁（D7）**
  - Red：新增 `tests/test_captured_fixtures_gate.py`，覆盖 `manifest.toml` 一致性、`bootstrap_example` 增量禁止、6 类脱敏负向样例、默认 `analyze --format json` 零正文检查，确认无 `manifest.toml` 时呈 Red。
  - Green：创建 `tests/fixtures/captured/manifest.toml`（登记全部 4 份语料）；同步更新 `scripts/verify_install.py` 的 `CAPTURED_FIXTURES`。
  - 验收：`.venv/bin/pytest tests/test_captured_fixtures_gate.py -q`

- [x] **T6 文档同步与全量隔离门禁**
  - 同步更新 `README.md`（`deepseek_chat` 升格说明、`--capability-alias` 用法）与 `specs/07-v0.3-dogfood-hardening/spec.md` 最终状态检查。
  - 验收：
    - `.venv/bin/pytest -q`
    - `.venv/bin/ruff check src tests`
    - `.venv/bin/mypy src tests`
    - `.venv/bin/python scripts/verify_install.py plugin-entrypoint`
    - 在无 `httpx`/`uvicorn` 的隔离 venv 中运行 `scripts/verify_install.py core-only`
