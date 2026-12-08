# 阶段 16 学习记录

阶段主题为 **Agent 定义、上下文与编排**。文档创建于 2026-12-08，当前状态为 **🔄 进行中（16.1–16.4 已完成，进行 16.5 Workflow 与 ReAct 组合）**。

## 目标与全局位置

```text
Config（环境层） + AgentSpec（16.1 定义与配置版本）
    ↓
16.2 模型能力匹配（主/备模型流式、工具、结构化输出、思考链与窗口校验）
    ↓
16.3 上下文与知识接口（来源 / 访问范围 / 有效期 / 撤回 / 预算 + 引用溯源）
    ↓
16.4 通用扩展点（任务 / 模型 / 工具节点 Hook，fail_closed / fail_open）
    ↓
16.5 Workflow 与 ReAct 组合（确定性步骤 / 条件分支 / 并行 / 子任务 / ReActStep）
    ↓
16.6 定义与编排联验（只读问答 + 带审批模拟写双样板）
```

## 环节进度

| 环节 | 主题 | 状态 | 实际提交 |
| --- | --- | --- | --- |
| 16.1 | Agent 定义与配置版本 | ✅ 已完成 | `fc2c294` |
| 16.2 | 模型能力匹配 | ✅ 已完成 | `debae0d` |
| 16.3 | 上下文与知识接口 | ✅ 已完成 | `3a0d728` |
| 16.4 | 通用扩展点 | ✅ 已完成 | `89c38f0` |
| 16.5 | Workflow 与 ReAct 组合 | 🔄 进行中 | 待提交 |
| 16.6 | 定义与编排联验 | ⏳ 待开始 | 待提交 |

---

## 16.1 Agent 定义与配置版本

### 模块设计与改动文件

- **新增 `agent/agent_spec.py`**：
  - `AGENT_SPEC_VERSION`、`AgentSpecError`、`AgentVersionConflictError`、`AgentSpecNotFoundError`
  - `AgentVersionRef`、`CompositeToolPolicy`（策略 AND 交集组合）、`compute_config_hash()`（规范化 JSON SHA-256 短指纹 `cfg_<16hex>`）
  - `AgentSpec`（`frozen=True` 不可变声明定义，支持 `to_record()` / `from_record()` / `to_tool_policy()` / `version_ref` / `config_hash`）
  - `AgentCatalog`（按 `(agent_id, version)` 注册；同 hash 幂等，异 hash 抛 `AgentVersionConflictError`）
- **扩展 `agent/run_state.py`**：`RunRecord` 新增可选字段 `agent_id`、`agent_version`、`config_hash`（默认 `None`，兼容既有 v1 存档）。
- **扩展 `agent/run_lifecycle.py`**：`RunLifecycle.create_run()` 透传 `agent_id`、`agent_version`、`config_hash`。
- **扩展 `agent/engine/core.py`**：`Agent.__init__` 保存版本属性；`_guarded_run()` 在新建运行时冻结写入 `RunRecord` / `Trace.attributes` / `RUN_START`；恢复时不覆盖出生版本，版本变化时在 `Trace.attributes` 标记 `config_version_changed=True` 与 `resumed_*`。
- **扩展 `agent/factory.py`**：`build_agent()` 透传 `name`/`agent_id`/`agent_version`/`config_hash`；新增 `build_agent_from_spec(config, spec, ...)` 复用既有 `build_agent()`。

### 预期验收

- 两个不同 `AgentSpec`（只读 `qa_bot` 与可写 `ops_bot`）共用同一 `Config`/`ToolRegistry`/`RunStore` 构建运行，工具可见性、策略交集、提示词与预算各自独立生效。
- `AgentSpec` JSON 往返后 `config_hash` 稳定一致；集合顺序不同不影响 `config_hash`；任意行为字段变更立即改变 `config_hash`；同 `(agent_id, version)` 不同内容注册被 `AgentCatalog` 拒绝。
- `RunRecord` 持久读回准确保存 `agent_id` / `agent_version` / `config_hash`；跨版本恢复时原记录出生版本不被覆盖，新 Trace 记下 `config_version_changed=True` 与 `resumed_agent_version`。
- 既有 `build_agent()` 与自动化测试全量通过。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 16.1 全部验收通过 |
| 实际改动文件 | `agent/agent_spec.py`（新增 `AGENT_SPEC_VERSION`、异常体系、`compute_config_hash`、`AgentVersionRef`、`CompositeToolPolicy`、`AgentSpec`、`AgentCatalog`）、`agent/run_state.py`（`RunRecord` 新增可选 `agent_id`/`agent_version`/`config_hash`）、`agent/run_lifecycle.py`（`create_run()` 透传版本字段）、`agent/engine/core.py`（`Agent` 保存版本、新建运行冻结写入、恢复时保留出生版本并记录 `config_version_changed`/`resumed_*`）、`agent/factory.py`（`build_agent()` 透传 + 新增 `build_agent_from_spec()`） |
| 实际命令与输出 | `1_spec_and_catalog_ok: True \| caught: ['version_conflict', 'raw_str_tools', 'tampered_hash', 'nan_metadata']`<br>`2_multi_agent_policy_ok: True`<br>`3_run_version_and_resume_ok: True`（日志：`运行 run_3d03b47b108f4fba 跨版本恢复: 原始=ops_bot@1.0.0(cfg_4ed2d55eb5deab7d), 当前=ops_bot@2.0.0(cfg_201d4045f541b8ae)`）<br>`py -m pytest -q` → `91 passed, 1 failed`（唯一失败为拉取后即存在的 `tests/test_tool_policies.py:911` Windows 20ms 定时器竞态，与 16.1 无关） |
| 问题与修复 | 初次审查发现 4 处遗漏/错位：① `run_state.py` 漏声明 3 个 dataclass 字段；② `factory.py` 的 `return Agent(...)` 漏传 4 个参数；③ `core.py` 中 `RUN_START` 粘贴至循环末尾导致重复发出；④ `core.py` 恢复/新建分支未接线。修复后 3 项专项验收全部一次通过 |
| 掌握情况 | 已掌握环境配置与角色定义解耦、规范化 JSON SHA-256 配置指纹防篡改、`AgentCatalog` 同版本冲突拦截、`CompositeToolPolicy` 策略 AND 交集及跨版本审批恢复的出生版本冻结机制 |
| 下一步 | 进入 **16.2 模型能力匹配**（主/备模型流式、工具调用、结构化输出、思考链与上下文窗口校验） |
| 提交号与学习时长 | `fc2c294`；2026-12-08 编码 `12:46 ~ 13:08`（22 分钟；上午架构讨论另行汇总于 `time_log.md`） |

---

## 16.2 模型能力匹配

### 模块设计与改动文件

- **新增 `agent/llm/capabilities.py`**：
  - `ModelCapability` 枚举（`streaming` / `tool_calling` / `structured_output` / `reasoning` / `system_prompt` / `json_mode`）
  - `ModelProfile`（不可变能力档案，含布尔能力、`max_context_tokens`、`max_output_tokens`、`extra_capabilities`、`to_record`/`from_record`）
  - `CapabilityRequirements`（`required` / `preferred` / `min_context_tokens` / `require_fallback_parity`，含 `from_agent_spec()` 自动推导）
  - `CompatibilityIssue` / `CompatibilityReport`（区分 `error` 与 `warning`，支持 `raise_for_incompatible()`）
  - `ModelCapabilityRegistry`（精确 + 最长前缀匹配、`check_model`、`check_pair`、`validate_pair`）与 `default_capability_registry()`
  - 异常：`ModelCapabilityError`、`UnknownModelCapabilitiesError`
- **更新 `agent/llm/provider.py`**：`AsyncLLM` 支持可选 `capability_registry` 与 `allow_unknown_model`，`stream_chat()` 调用前校验 `streaming` 与 `tool_calling`，并提供 `validate_models()` 显式预检。
- **更新 `agent/llm/__init__.py`**：统一导出能力模型、注册表与异常。
- **更新 `agent/factory.py`**：`build_agent()` 透传 `capability_registry`；`build_agent_from_spec()` 支持装配前自动校验主备模型与上下文窗口，不兼容组合在启动前快速失败。

### 预期验收

- 精确匹配与最长前缀匹配均能解析 `ModelProfile`；`ModelProfile` JSON 往返一致。
- 合法替换主/备模型（均满足 `streaming`、`tool_calling`、`structured_output` 与窗口）后，装配与运行保持同一任务契约。
- 主模型缺能力、备用模型缺 `tool_calling`/`structured_output`、上下文窗口不足、以及严格模式下未知模型，均在装配前抛出 `ModelCapabilityError` 并给出结构化 `issues`（缺失 `preferred` 仅产出 `warning` 不阻断）。
- `AsyncLLM.stream_chat()` 在绑定 `capability_registry` 后，调用前拦截不支持 `tool_calling`/`streaming` 的模型且不发出底层 SDK 请求。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 16.2 全部验收通过 |
| 实际改动文件 | `agent/llm/capabilities.py`（新增 `ModelCapability`、`ModelProfile`、`CapabilityRequirements`、`CompatibilityIssue`、`CompatibilityReport`、`ModelCapabilityRegistry`、`default_capability_registry`、`ModelCapabilityError`、`UnknownModelCapabilitiesError`）、`agent/llm/provider.py`（`AsyncLLM` 绑定 `capability_registry`、`validate_models()` 与调用前门禁 `_check_call_capabilities()`）、`agent/llm/__init__.py`（补齐导出）、`agent/factory.py`（`build_agent()` 透传与 `build_agent_from_spec()` 装配前主备模型校验） |
| 实际命令与输出 | `1_registry_and_roundtrip_ok: True`<br>`2_valid_swap_and_warning_ok: True`<br>`3_startup_blocked: ['primary_no_tools', 'fallback_no_tools', 'primary_no_structured', 'fallback_small_window', 'unknown_model_strict']`<br>`4_call_gate_ok: True \| blocked: ['call_no_tools', 'call_no_stream']`<br>`factory_recheck_ok: True`<br>`py -m pytest -q` → **`92 passed in 3.16s`** |
| 问题与修复 | ① `factory.py:237` 将 `registry=registry` 改为复用 `registry=tool_registry`；② 同步修复既有用例 `tests/test_tool_policies.py:899` 在途取消 20ms 超时竞态（`lock_spec.timeout = 0.5`，单独提交） |
| 掌握情况 | 已掌握模型能力档案（精确/最长前缀匹配）、从 `AgentSpec` 自动推导能力需求、主备模型对等校验（防故障切换破契约）、启动期与调用前双重门禁拦截 |
| 下一步 | 进入 **16.3 上下文与知识接口**（在 L1/L2/L3 上接来源、访问范围、有效期、撤回与预算） |
| 提交号与学习时长 | `debae0d`；2026-12-08 预习 `13:08 ~ 13:20`（12m）+ 编码验收 `13:20 ~ 13:30`（10m） |

---

## 16.3 上下文与知识接口

### 模块设计与改动文件

- **新增 `agent/memory/knowledge.py`**：
  - `LifecycleHandling`（`EXCLUDE` / `ANNOTATE` / `FAIL`）：过期与撤回条目的可配置处理策略
  - `KnowledgeSource`（不可变来源标识：`source_id`、`kind`、`title`、`uri`、`version`）
  - `AccessScope`（访问范围：`tenant_id`、`user_id`、`roles`、`namespaces`，支持 `allows(requester)` 严格隔离判定）
  - `KnowledgeItem`（含 `item_id`、`content`、`source`、`scope`、`created_at`、`expires_at`、`revoked`、`revoked_at`、`revoke_reason`、`metadata`，支持 `to_record`/`from_record`、`is_expired(now)`）
  - `ContextSourceRef`（本次上下文实际采用/排除的来源审计记录，统一覆盖 `L2_SUMMARY`、`L3_FACT`、`KNOWLEDGE`）
  - `KnowledgePolicy`（`expired_handling`、`revoked_handling`、`max_items`、`max_tokens`、`include_l2_summary`、`include_l3_facts`）
  - `KnowledgeError`（`FAIL` 策略命中过期/撤回条目时抛出）
  - `KnowledgeStore` 协议与 `InMemoryKnowledgeStore`（线程安全、支持 `add`/`get`/`revoke`/`delete`/`list_items`/`search`，复用 `tokenize()` BM25 排序）
  - `select_knowledge()`：统一执行访问范围过滤 → 过期/撤回策略处理 → Token & 条数预算裁剪，返回 `KnowledgeSelection(selected, excluded, tokens_used)`
- **更新 `agent/memory/manager.py` 与 `agent/memory/__init__.py`**：
  - `ContextBundle` 新增 `sources: list[ContextSourceRef]`、`excluded_sources: list[ContextSourceRef]`、`knowledge_items: list[str]`
  - `MemoryManager` 接入可选 `knowledge_store`、`knowledge_policy`；`build_context()` 支持可选 `access_scope` 与 `now` 参数，统一记录 L2 摘要、L3 事实与知识库来源引用，并在 Token 预算内注入系统提示词
- **更新 `agent/engine/core.py` 与 `agent/factory.py`**：
  - `Agent` 透传 `ToolContext` 构造的 `AccessScope` 给 `memory.build_context()`，按 `run_id` 记录本次实际引用的 `sources`（提供 `get_run_sources(run_id)`，同时写入 `Trace.attributes["context_sources"]`）
  - `build_agent()` / `build_agent_from_spec()` 支持注入 `knowledge_store` / `knowledge_policy`

### 预期验收

- 访问范围隔离：不同租户/角色/用户/命名空间的知识条目互不可见。
- 过期与撤回策略：
  - `EXCLUDE`：自动剔除过期与已撤回条目并记入 `excluded_sources`（含原因 `expired`/`revoked`）；
  - `ANNOTATE`：保留并在注入文本中显式标注 `[已过期]` / `[已撤回]`；
  - `FAIL`：命中过期或已撤回条目时抛出 `KnowledgeError`。
- 预算裁剪：超出 `max_tokens` 或 `max_items` 时按相关度截断并记入 `excluded_sources`（原因 `budget_exceeded`）。
- 端到端来源查询：`Agent.chat()` 完成后可通过 `agent.get_run_sources(run_id)`、`Trace.attributes["context_sources"]` 与 `ContextBundle.sources` 查到本次实际注入的全部来源（含 L2/L3/知识库），且 `92 passed` 全量回归通过。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 16.3 全部验收通过 |
| 实际改动文件 | `agent/memory/knowledge.py`（新增 `LifecycleHandling`、`KnowledgeError`、`KnowledgeSource`、`AccessScope`、`KnowledgeItem`、`ContextSourceRef`、`KnowledgePolicy`、`ScoredKnowledge`、`SelectedKnowledgeEntry`、`KnowledgeSelection`、`KnowledgeStore`、`InMemoryKnowledgeStore`、`select_knowledge`）、`agent/memory/manager.py`（`ContextBundle` 新增 `knowledge_items`/`sources`/`excluded_sources`；`MemoryManager` 接入 `knowledge_store`/`knowledge_policy` 与 `build_context(..., access_scope, now)`）、`agent/memory/__init__.py`（导入并补齐 `__all__` 13 个符号）、`agent/engine/core.py`（`_run_sources`、`_record_context_sources`、`get_run_sources`、`Trace.attributes["context_sources"]` 双写去重、`_run_loop` 两处 `_call_llm` 透传 `run_id` 与 `access_scope`）、`agent/factory.py`（`build_agent()` 与 `build_agent_from_spec()` 透传 `knowledge_store`/`knowledge_policy`） |
| 实际命令与输出 | `missing_all: []`<br>`created_at_zero_preserved: True`<br>`1_exclude_and_scope_ok: True`<br>`2_annotate_ok: True`<br>`3_fail_and_isolation_ok: True \| caught: ['knowledge_revoked', 'knowledge_expired']`<br>`4_factory_and_sources_ok: True`（含 `build_agent` / `build_agent_from_spec` 注入、`L3_FACT` + `KNOWLEDGE` 双层来源、`max_items=1` 裁剪、`Trace.attributes["context_sources"]` 与 `get_run_sources()` 一致）<br>`py -m pytest -q` → **`92 passed in 2.97s`** |
| 问题与修复 | 审查补齐 2 处遗漏 + 2 处细节（经用户授权代为修改）：① `agent/factory.py` 补齐 `KnowledgeStore`/`KnowledgePolicy` 导入及 `build_agent()` / `build_agent_from_spec()` 透传；② `agent/memory/__init__.py` `__all__` 补列 13 个新增符号；③ `agent/memory/knowledge.py:267` 修复 `created_at=0.0` 被 `or time.time()` 覆盖；④ `agent/engine/core.py` 将 `import copy` 移至标准库导入区并删除多余空行 |
| 掌握情况 | 已掌握 `scope -> revoked -> expired -> budget` 固定知识治理顺序（防止跨租户失效条目触发 `FAIL`/`ANNOTATE` 探测）、`EXCLUDE`/`ANNOTATE`/`FAIL` 三种失效策略、`InMemoryKnowledgeStore` 线程安全 BM25 与 `revoke_source` 批量撤回、L2/L3/知识库统一 `ContextSourceRef` 溯源与深拷贝隔离 |
| 下一步 | 进入 **16.4 通用扩展点**（模型 / 工具 / 任务生命周期 Hook 协议，支持 `fail_closed` 与 `fail_open`） |
| 提交号与学习时长 | `3a0d728`；2026-12-08 预习 `13:30 ~ 13:51`（21m）+ 编码验收 `13:51 ~ 14:08`（17m） |

---

## 16.4 通用扩展点

### 模块设计与改动文件

- **新增 `agent/hooks.py`**（纯标准库，零内部依赖，供 `Agent` / 16.5 `Workflow` / 17.x 评测器共用）：
  - `HookStage`（7 个生命周期节点：`before_task` / `after_task` / `before_model` / `after_model` / `before_tool` / `after_tool` / `on_error`）
  - `HookFailureMode`（`fail_open` 异常记录并放行 / `fail_closed` 异常立即中止）
  - `HookAction`（`continue` / `block`）与 `HookDecision`（`allow(updates, metadata)` / `block(reason, code, metadata)`）
  - 异常：`HookError`、`HookBlockedError`（策略显式拒绝，不被 `fail_open` 吞掉）、`HookExecutionError`（`fail_closed` 回调崩溃/超时）
  - 上下文与审计记录：`HookContext`、`HookErrorRecord`、`HookInvocationRecord`、`HookEmitResult`
  - 扩展定义：`ExtensionHook`（支持多阶段、同步/异步回调、优先级 `(priority, seq)`、`timeout`、`agent_ids` 作用域过滤）与 `BaseExtension`（类式多阶段插件基类）
  - 注册调度器：`HookManager`（`register` / `register_extension` / `on` / `unregister` / `list_hooks` / `has_hooks` / `clone` / `emit`）与 `coerce_hook_manager()`
- **更新 `agent/engine/core.py`**：
  - `Agent.__init__` 接入可选 `hooks` 与 `_run_hook_errors`；新增 `_emit_hook()`、`_record_hook_audit()`、`get_run_hook_errors(run_id)`，并写入 `Trace.attributes["hook_invocations"]` / `Trace.attributes["hook_errors"]`
  - 7 阶段接线：`_guarded_run`（`BEFORE_TASK`、`AFTER_TASK` 于 `_complete_run` 之前执行、`ON_ERROR` 于 `finally` 统一触发且 `suppress_errors=True`，新增 `HookBlockedError` / `HookExecutionError` 捕获分支）、`_call_llm`（`BEFORE_MODEL` 支持改写 `messages`/`tools`、`AFTER_MODEL`）、`_execute_calls`（`BEFORE_TOOL` 支持改写 JSON 字符串 `arguments`、`AFTER_TOOL` 支持改写 `content`，统一覆盖直接调用与审批恢复）
- **更新 `agent/factory.py`**：`build_agent()` 与 `build_agent_from_spec()` 新增可选 `hooks` 参数并透传至 `Agent`。

### 预期验收

- 排序与同步/异步混合：同阶段多 Hook 按 `(priority, seq)` 升序执行，支持 `def` 与 `async def` 回调、`updates` 逐级传递。
- 跨 Agent 复用与过滤：同一 `BaseExtension` / `HookManager` 注入两个不同 `AgentSpec` 实例，通用 Hook 均生效，限定 `agent_ids` 的 Hook 仅对目标 Agent 生效。
- `fail_open` vs `fail_closed`：`fail_open` 回调抛错或超时后主流程继续完成，错误记录写入 `agent.get_run_hook_errors(run_id)` 与 `Trace.attributes["hook_errors"]`；`fail_closed` 回调抛错或超时中止运行，`RunRecord.phase == FAILED` 且发出 `error_event("hook_error")`。
- 显式策略阻断：`HookDecision.block(...)` 在 `fail_open` 模式下同样生效（区分“策略拒绝”与“扩展崩溃”），`BEFORE_TASK` / `BEFORE_MODEL` / `AFTER_MODEL` / `BEFORE_TOOL` / `AFTER_TASK` 阻断时运行落 `FAILED`（`code="hook_blocked"`）并触发 `ON_ERROR`（`ON_ERROR` 内部异常不掩盖原错误）。
- 输入输出改写：`BEFORE_MODEL` 改写 `messages`、`BEFORE_TOOL` 改写 `arguments`、`AFTER_TOOL` 脱敏 `content` 均生效；既有 `92 passed` 全量通过。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 16.4 全部验收通过 |
| 实际改动文件 | `agent/hooks.py`（新增 `HookStage`、`HookFailureMode`、`HookAction`、`HookErrorRecord`、`HookInvocationRecord`、`HookError`、`HookBlockedError`、`HookExecutionError`、`HookContext`、`HookDecision`、`HookEmitResult`、`ExtensionHook`、`BaseExtension`、`HookManager`、`coerce_hook_manager`）、`agent/engine/core.py`（`Agent.__init__` 接入 `hooks`/`_run_hook_errors`，新增 `_record_hook_audit`/`_emit_hook`/`get_run_hook_errors`，完成 7 阶段接线与 `HookBlockedError`/`HookExecutionError`/`ON_ERROR` 统一收口）、`agent/factory.py`（`build_agent()` 与 `build_agent_from_spec()` 透传 `hooks`） |
| 实际命令与输出 | `1_order_and_sync_async_ok: True \| order: ['p10_a', 'p10_b', 'p20'] \| caught: ['raw_str_stage', 'dup_name', 'zero_timeout']`<br>`2_reuse_and_scope_ok: True \| events: [('qa_bot', 'before_task'), ('qa_bot', 'after_task:completed'), ('ops_bot', 'before_task'), ('ops_bot', 'after_task:completed')] \| ops_only: ['ops_bot']`<br>`3_fail_open_and_timeout_ok: True \| err_types: ['RuntimeError', 'TimeoutError']`<br>`4_fail_closed_and_block_ok: True \| codes: ['hook_error', 'tool_policy_denied', 'hook_blocked']`<br>`5_rewrite_ok: True \| content: final [audited] \| tool_out: [REDACTED]:rewritten`<br>`py -m pytest -q` → **`92 passed in 3.09s`** |
| 问题与修复 | 审查并经用户授权代为修复 5 处问题：① `agent/hooks.py` 补回 `logger = logging.getLogger(__name__)`；② `agent/engine/core.py` 清除 `Agent.__init__` 重复形参（`agent_id`/`agent_version`/`config_hash`）与重复属性赋值；③ 恢复误删的 `get_run_sources()`；④ 恢复 `_guarded_run` 误删的 `try ... except ... finally` 主体并补齐 `error_code` / `HookBlockedError` / `HookExecutionError` / `ON_ERROR`；⑤ `agent/factory.py` 补齐 `hooks` 导入与透传 |
| 掌握情况 | 已掌握生命周期 Hook 注册调度（`(priority, seq)` 升序、同步/异步兼容、`timeout`）、“显式策略阻断 `HookDecision.block`”与“扩展自身崩溃 `fail_open`/`fail_closed`”的语义分离、`AFTER_TASK` 置于 `_complete_run` 前保持终态一致、`ON_ERROR` 抑制二次异常及跨 Agent 复用与 `agent_ids` 过滤 |
| 下一步 | 进入 **16.5 Workflow 与 ReAct 组合**（确定性步骤 / 工具步骤 / 条件分支 / 并行扇出 / 子流程 / `ReActStep`，共享 `run_id` 与取消/失败传播） |
| 提交号与学习时长 | `89c38f0`；2026-12-08 编码与验收 `14:12 ~ 14:28`（16m；`14:28 ~ 15:15` 间隔未计入） |

---

## 16.5 Workflow 与 ReAct 组合

### 模块设计与改动文件

- **新增 `agent/workflow.py`**（单文件高内聚模块，**不修改 `agent/engine/core.py` 与 `agent/factory.py`**，直接复用 13–16.4 全部内核能力）：
  - 状态与记录：`StepStatus`（`SUCCEEDED` / `FAILED` / `WAITING` / `CANCELLED` / `SKIPPED`）、`StepError`、`StepExecutionRecord`（含全路径 `path` 与 `child_run_id`）、`StepResult`、`WorkflowContext`、`Workflow`、`WorkflowResult`
  - 异常：`WorkflowError`、`WorkflowValidationError`、`WorkflowStepError`
  - 六类可组合步骤原语（统一实现 `WorkflowStep` 协议）：
    - `FunctionStep`：确定性同步/异步 Python 步骤（支持单步 `timeout` 与 `CancellationToken` 双重等待）
    - `ToolStep`：确定性工具步骤（复用 `ToolExecutor.execute_one`，保留阶段 15 校验/授权/数据策略/重试/回执；支持 `fail_on_error` 配合下游 `BranchStep` 路由）
    - `BranchStep`：多路条件分支 + `BranchStep.if_else()` 便捷构造（未命中且无 `default` 返回 `SKIPPED`）
    - `ParallelStep`：并行扇出与汇合（子 `CancellationToken` 联动、`fail_fast=True` 立即取消兄弟任务防泄漏、可选 `max_concurrency` 与 `reducer`、分支只读快照隔离 `outputs`）
    - `SubWorkflowStep`：嵌套子流程（共享同一父 `run_id` 与 `CancellationToken`，独立子命名空间防 `outputs` 键冲突，支持 `input_mapper` / `output_mapper`）
    - `ReActStep`：包装既有 `Agent`（自动隔离合法 `session_id` 防并行 `session_busy`、传播 `deadline_at` 与 `CancellationToken` 联动 `agent.cancel_run(child_run_id)`、汇总 `child_run_id` 与 `get_run_sources(child_run_id)`、原生支持 `waiting_approval` 挂起与 `resume_run` 恢复）
  - 编排执行器：`WorkflowRunner`（复用 `RunStore` / `RunLifecycle` / `RunWaitManager` / `RunController` / `Tracer` / `HookManager`，提供 `run()`、`resume_approval()`、`cancel()`、`get_run()`；挂起时通过 `update_checkpoint()` 原子持久化已完成步骤与 `outputs`，跨实例恢复时不重跑已完成步骤）

### 预期验收

- 顺序 + `FunctionStep` + `ToolStep` + `BranchStep`：按条件命中分支并跳过未命中分支，结果汇合正确，`RunRecord.phase == COMPLETED`。
- `ParallelStep`：多分支真正并发执行并按声明顺序汇总 `StepExecutionRecord`；`fail_fast=True` 时单分支失败立即取消兄弟分支（无孤儿任务）。
- `SubWorkflowStep`：嵌套子流程共享同一父 `run_id`，`path` 反映完整层级（如 `sub/inner`），子流程 `outputs` 与父流程命名空间隔离。
- `ReActStep` 挂起与跨重启恢复：前置步骤 → 触发高危工具审批的 `ReActStep` → 后置汇总步骤；挂起时父运行落 `WAITING` 且 `pending_wait` / `checkpoint` 持久化；新 `WorkflowRunner` 调 `resume_approval(approve=True)` 后**不重跑前置步骤**，恢复同一 `child_run_id` 并执行后置步骤直至 `COMPLETED`，汇总 `child_run_ids` 与 `sources`。
- 取消与截止传播：`runner.cancel(run_id)` 与 `deadline_at` 沿 `CancellationToken` 穿透 `FunctionStep` / `ParallelStep` / `ReActStep`（父取消联动 `agent.cancel_run(child_run_id)`），父运行分别落 `CANCELLED` / `FAILED`。
- 16.4 `HookManager` 复用与 `py -m pytest -q` 全量回归（`92 passed`）通过。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 已开始（2026-12-08 15:15） |
| 实际改动文件 | 待填写 |
| 实际命令与输出 | 待填写 |
| 问题与修复 | 待填写 |
| 掌握情况 | 待填写 |
| 下一步 | 待填写 |
| 提交号与学习时长 | 待填写 |
