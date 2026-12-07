# 阶段 15 学习记录

阶段主题为 **工具结果与执行策略**。文档创建于 2026-12-07，当前状态为 **✅ 已完成（15.1～15.6 全部验收通过，回归基线升级为 92 passed + 12/12 eval PASSED，下一步进入阶段 16.1 Agent 定义与配置版本）**。

## 目标与全局位置

阶段 13–14 建好了独立运行记录、任务契约与持久恢复骨架；阶段 15 在既有工具注册与并发执行器之上补齐企业级“工具治理流水线”：

```text
引擎 / 审批恢复 发起 ToolCall
    ├─▶ 15.2 执行上下文与授权     （调用方身份/角色/可见与执行双门禁）
    ├─▶ 15.3 数据发送策略         （主模型/备模型/工具/评测统一外发过滤与脱敏）
    ├─▶ 15.4 重试、预算和中断     （只读重试 + LoopGuard + deadline + Token/次数预算 + 取消）
    ├─▶ 15.5 动作回执与防重       （稳定 action_key + 回执落盘 + 对账防双写）
    │         ▼ 执行工具 func(**args)
    └─▶ 15.1 结构化工具结果       （输出契约校验 + 细粒度错误分类 + SUCCEEDED/FAILED/UNKNOWN）
              ▼
        15.6 工具策略联验         （全链路异常压测 + 回归基线）
```

## 环节进度

| 环节 | 主题 | 状态 | 实际提交 |
| --- | --- | --- | --- |
| 15.1 | 结构化工具结果 | ✅ 已完成 | `b3f2ce8` |
| 15.2 | 执行上下文与授权 | ✅ 已完成 | `f5d1237` |
| 15.3 | 数据发送策略 | ✅ 已完成 | `9dee0bc` |
| 15.4 | 重试、预算和中断 | ✅ 已完成 | `1dc8b07` |
| 15.5 | 动作回执与防重 | ✅ 已完成 | `ae80430` |
| 15.6 | 工具策略联验 | ✅ 已完成 | `study(stage-15.6)` |

---

## 15.1 结构化工具结果

### 原理与模块设计

- **新增 `agent/tools/contracts.py`**：
  - `ToolResultStatus`：`SUCCEEDED` / `FAILED` / `UNKNOWN`（三态替代纯布尔）
  - `ToolErrorCategory`：覆盖未知工具、参数错、输出违规、越权、数据策略拦截、超预算、取消、超时、临时故障、执行异常与状态未知
  - `ToolErrorDetail`：结构化工具错误，支持 `to_task_error()` 映射到阶段 13 `TaskError`
  - `ToolOutputEnvelope`：工具可选显式回报结构化状态（含 `UNKNOWN` 待核对）
  - `ToolResult`：保留 V1.0 全部字段（`tool_call_id`/`name`/`content`/`ok`/`error_type`/`duration_ms`），扩展 `status`/`data`/`error`/`needs_verification` 与 `to_task_result()`
  - `validate_tool_output()` & `summarize_tool_results_for_task()`：校验声明的 `output_model` 与 JSON 可编码性，把 `UNKNOWN` 工具结果明确映射回任务的 `TaskOutcome.NEEDS_VERIFICATION`。
- **扩展 `agent/tools/base.py`**：`ToolSpec` / `ToolRegistry.tool()` / `ToolRegistry.add()` 支持可选 `output_model: type[BaseModel] | None`，并补充 `to_output_schema()`。
- **升级 `agent/tools/executor.py` 与 `agent/tools/__init__.py`**：
  - 接入输出契约校验（不合规返回 `invalid_output`）；
  - 区分只读工具超时（`FAILED` + `retryable=True`）与写/高危工具超时（`UNKNOWN` + `needs_verification=True` + `retryable=False`，显式标注同步线程后台状态未知）；
  - 100% 保持既有 78 项单测与 12 条回放向后兼容。

### 预期验收

- 合法入参且符合 `output_model` 的工具返回 `status=SUCCEEDED`、`ok=True` 及结构化 `data`。
- 违反 `output_model`（缺字段/错类型/`NaN`）被拦截为 `status=FAILED`、`error_type="invalid_output"`、`error.category=INVALID_OUTPUT`。
- 只读工具超时返回 `status=FAILED`、`retryable=True`、`needs_verification=False`；写/高危同步工具超时返回 `status=UNKNOWN`、`needs_verification=True`、`retryable=False`。
- 工具返回 `ToolOutputEnvelope(status=UNKNOWN, ...)` 或写工具超时时，经 `to_task_result()` / `summarize_tool_results_for_task()` 可准确回传 `TaskOutcome.NEEDS_VERIFICATION` 且不会误报成功。
- 既有 `py -m pytest -q`（78 passed）全部继续通过。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 15.1 全部验收通过 |
| 实际改动文件 | `agent/tools/contracts.py`（新增三态 `ToolResultStatus`、`ToolErrorCategory`、`ToolErrorDetail`、`ToolOutputEnvelope`、`validate_tool_output`、`ToolResult`、`summarize_tool_results_for_task`）、`agent/tools/base.py`（`output_model` 与 `to_output_schema`）、`agent/tools/executor.py`（接入输出契约校验与读写超时分流）、`agent/tools/__init__.py`（统一导出） |
| 实际命令与输出 | `1_output_contract_ok: True \| invalid_caught: True`<br>`2_timeout_split_ok: True \| write_unknown: True`<br>`3_task_bridge_ok: True`<br>`4_all_ok_summary: True`<br>`py -m pytest -q` → **`78 passed in 2.47s`** |
| 问题与修复 | 首次运行时 `contracts.py` 重复粘贴了 `to_task_result` 漏掉 `summarize_tool_results_for_task`，`executor.py` 替换 `_run`/`execute_one` 时漏掉末尾 `execute_batch`；逐一补齐后全部一次通过 |
| 掌握情况 | 已掌握工具三态结果（`SUCCEEDED`/`FAILED`/`UNKNOWN`）、输出契约与 `allow_nan=False` 严格校验、只读超时与同步写超时分流语义及未知结果向阶段 13 `TaskOutcome.NEEDS_VERIFICATION` 回传机制 |
| 下一步 | 进入 15.2 执行上下文与授权（扩展 `ToolContext` + 可见/执行双门禁鉴权） |
| 提交号与学习时长 | `b3f2ce8`；2026-12-07 `09:44 ~ 10:28`（44 分钟） |

---

## 15.2 执行上下文与授权

### 原理与模块设计

- **新增 `agent/tools/policy.py`**：定义 `AuthorizationDecision`、`ToolPolicy` 协议、`AllowAllToolPolicy`（默认向后兼容）与 `RuleBasedToolPolicy`（支持黑名单、白名单、最高风险等级、工具/策略级角色与权限要求及自定义动态校验器）。
- **扩展 `agent/tools/base.py`**：
  - `ToolContext` 增加 `run_id`、`tenant_id`、`roles`、`permissions`、`invocation_source`（全带默认值兼容 V1.0）；
  - `ToolSpec` / `ToolRegistry.tool()` / `ToolRegistry.add()` 增加可选 `required_roles`、`required_permissions`。
- **升级 `agent/tools/executor.py` 与 `agent/tools/__init__.py`**：
  - `ToolExecutor` 注入 `policy: ToolPolicy | None`，提供 `visible_tool_names()`、`authorize()`、`openai_schemas(ctx=...)`；
  - `execute_one()` 在执行工具前强制校验 `policy.authorize(spec, ctx)`，未授权返回 `error_type="unauthorized"` 与 `ToolErrorCategory.UNAUTHORIZED`，绝不执行副作用。
- **接线 `agent/engine/core.py`**：
  - `Agent` 统一通过 `_build_tool_context()` 生成运行期上下文；
  - `_run_loop()` 按上下文过滤可见工具，且高危未授权直接走执行拒绝而非挂起审批；
  - `chat_stream()` / `chat()` / `resume()` / `resume_run()` 均支持 `tool_ctx`，确保**直接调用和审批恢复应用完全相同的授权规则**（审批等待期间权限被撤回，恢复时立刻拦截且不落盘）。

### 预期验收

- 不同角色的 `ToolContext` 看到不同的 `openai_schemas(ctx=...)`（访客看不到受限写工具，管理员看得到）。
- 直接调用受限工具（绕过可见列表强行调用）被 `ToolExecutor` 拦截为 `unauthorized` 且函数体不执行。
- 端到端引擎验证：管理员触发高危写文件挂起审批后，在审批恢复（`resume_run` / `resume`）时切换为降权后的 `ToolContext`（撤销写权限），即便 `approve=True` 也被同一授权策略拦死，沙箱文件绝不被写入；恢复权限后再次批准则正常写盘。
- 既有 78 项单测继续全部通过。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 15.2 全部验收通过 |
| 实际改动文件 | `agent/tools/policy.py`（新增 `AuthorizationDecision`、`ToolPolicy`、`AllowAllToolPolicy`、`RuleBasedToolPolicy`）、`agent/tools/base.py`（`ToolContext` 扩 `run_id`/`tenant_id`/`roles`/`permissions`/`invocation_source`，`ToolSpec`/`ToolRegistry` 扩 `required_roles`/`required_permissions`）、`agent/tools/executor.py`（注入 `policy`、`authorize()`、`visible_tool_names()`、`openai_schemas(ctx=...)` 与 `execute_one()` 执行入口硬鉴权）、`agent/tools/__init__.py`（补齐导出）、`agent/engine/core.py`（`_build_tool_context`、直接调用与 `resume`/`resume_run` 审批恢复统一透传 `tool_ctx`） |
| 实际命令与输出 | `1_direct_auth_ok: True`<br>`2_engine_direct_denied: True`<br>`3_resume_revoked_blocked: True`<br>`4_resume_authorized_ok: True`<br>`py -m pytest -q` → **`78 passed in 2.66s`** |
| 问题与修复 | ① `core.py` 初期漏改 `chat_stream`/`chat`/`_chat_body`/`resume`/`resume_run` 透传（应用户要求代补）；② `_run_loop` 与 `collect` 处各有 1 处误粘贴重复参数（应用户要求代删）；③ 验收脚本构造 `MemoryManager` 与 `ScriptedLLM` 参数改用仓库实际签名 `ContextWindowBuilder` 与列表脚本后 4 项全绿 |
| 掌握情况 | 已掌握“模型可见裁剪 + 执行入口硬鉴权”双门禁复用同一 `ToolPolicy`、未授权高危调用直接拒绝不建假审批，以及审批挂起期间被撤权后恢复执行同样被拦截的安全闭环 |
| 下一步 | 进入 15.3 数据发送策略（主模型/备模型/工具/评测统一外发过滤与脱敏） |
| 提交号与学习时长 | `f5d1237`；2026-12-07 `10:44 ~ 11:18`（34 分钟） |

---

## 15.3 数据发送策略

### 原理与模块设计

- **新增 `agent/data_policy.py`**：
  - `DataPurpose`（`GENERATION` / `FALLBACK` / `SUMMARY` / `TOOL_CALL` / `EVALUATION`）与 `PolicyAction`（`ALLOW` / `REDACT` / `DROP` / `BLOCK`）；
  - `DataPolicyViolationError`、`EgressContext`、`EgressDecision`、`EgressRule`（支持 `fnmatch` 接收方通配、用途过滤、`allow_recipient` 禁发开关、字段黑白名单与预编译文本正则）；
  - `DataEgressPolicy` 协议、`AllowAllDataPolicy`（默认深拷贝放行，100% 兼容旧基线）与 `RuleBasedDataPolicy`（含 `default_safe()` 内置脱敏规则，递归扫描 `dict`/`list`/`str` 且绝不修改原输入）。
- **4 路外发入口统一接线**：
  - `agent/llm/provider.py`：`AsyncLLM` 按主/备模型逐次执行 `_prepare_messages()`（主模型用 `self.purpose`，降级备模型用 `DataPurpose.FALLBACK`）并把命中字段写入 `Span`；新增 `PolicyEnforcingLLM` 包装任意 `LLMClient`（覆盖离线评测 `ReplayLLM` 与单测 `ScriptedLLM`）。
  - `agent/tools/executor.py`：`ToolExecutor._run()` 在注入 `ToolContext` 之前审查业务参数 `validated`，拦截时复用 15.1 预留的 `ToolErrorCategory.DATA_POLICY_BLOCKED` 且不执行工具函数体。
  - `agent/engine/core.py`：`_guarded_run()` 捕获 `DataPolicyViolationError`，原子落盘 `FAILED` 并吐出标准错误事件 `data_policy_blocked`。
  - `agent/factory.py` & `eval/run_eval.py`：`build_agent()` 将同一份 `data_policy` 统一注入模型和 `ToolExecutor`（顺手支持 `policy` 透传），`evaluate_case()` 支持 `data_policy` 并以 `DataPurpose.EVALUATION` 运行。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 15.3 全部验收通过 |
| 实际改动文件 | `agent/data_policy.py`（用户手写核心策略引擎）、`agent/llm/provider.py`、`agent/tools/executor.py`、`agent/engine/core.py`、`agent/factory.py`、`eval/run_eval.py`（应用户要求代接 5 处胶水接线） |
| 实际命令与输出 | 第 1 步：`1_redact_and_isolated: True \| hits: ['phone', 'messages[0].content:api_key', 'messages[0].content:phone']`、`2_whitelist_drop: True`、`3_recipient_guard: True`、`4_allow_all: True`<br>第 2 步 4 路联验：`1_llm_primary_fallback: True`、`2_tool_redact_block: True`、`3_eval_and_engine_block: True`<br>`py -m pytest -q` → **`78 passed in 1.92s`**<br>`py -m eval.run_eval` → **12/12 全部 `PASSED`**（轨迹召回 `100.0%`、幻觉率 `0.0%`、忠实度 `5.00/5.0`、自愈 `100.0%`） |
| 问题与修复 | 验收脚本初版将 `eval.run_eval.evaluate_case` 误写为 `run_case`，修正导入名后全部一次通过 |
| 掌握情况 | 已掌握接收方/用途/字段/正则统一外发审查、递归深拷贝防污染、主备模型分流策略、在注入 `ToolContext` 前过滤工具参数以及通过 `PolicyEnforcingLLM` 让离线评测与真实模型共用同一发送规则 |
| 下一步 | 进入 15.4 重试、预算和中断（只读工具重试 + LoopGuard + deadline + Token/调用预算 + 取消） |
| 提交号与学习时长 | `9dee0bc`；2026-12-07 `20:43 ~ 21:26`（43 分钟） |

---

## 15.4 重试、预算和中断

### 原理与模块设计

- **新增 `agent/execution_policy.py`**：
  - `TransientToolError`、`BudgetExceededError`（`code="budget_exceeded"`）、`LoopTrippedError`（`code="loop_guard_tripped"`）与 `is_transient_exception()`；
  - `RetryPolicy`（默认 `max_retries=0`、`read_only_only=True`，100% 兼容 V1.0 与 `chaos_transient_timeout`）：提供 `should_retry()`、`backoff_seconds()` 指数退避，以及 `effective_timeout()` 联动运行 `deadline_at` 收紧单次工具超时；
  - `sleep_with_cancel()`：退避期间监听 `CancellationToken.wait_cancelled()`，取消时毫秒级打断；
  - `RunBudget`（`max_total_tokens`、`max_tool_calls`、`max_llm_calls` 全默认 `None`，`fail_on_loop_trip=False`）与 `BudgetTracker`（`consume_llm_call()`、`consume_tool_call()`、`add_usage()`、`snapshot()`）。
- **切断两处运行时循环依赖**：
  - `agent/run_control.py`、`agent/run_wait.py`、`agent/run_lifecycle.py`：`AgentEvent` 移入 `if TYPE_CHECKING:`（`phase_changed_event()` 内延迟导入）；
  - `agent/execution_policy.py`：`RiskLevel` 移入 `if TYPE_CHECKING:` 并在 `should_retry()` 内延迟导入，消除 `execution_policy → tools/__init__ → tools/executor → execution_policy` 环路。
- **主链路 3 文件接线**：
  - `agent/tools/executor.py`：新增 `_await_with_cancel()` 并发等待工具协程与取消令牌；`ToolExecutor` 注入 `retry_policy`，`execute_one`/`execute_batch`/`_run` 透传 `token`；重试循环在**退出 `_semaphore` 后**执行 `sleep_with_cancel()` 避免占坑；`RunCancelledError`/`RunDeadlineExceededError`（后者继承 `TimeoutError`）优先重抛不被误判为工具超时；副作用工具（`WRITE`/`HIGH_RISK`）绝不自动重试，超时仍返回 `UNKNOWN` + `needs_verification=True`。
  - `agent/engine/core.py`：`Agent` 支持 `default_budget` 与单次 `budget`（覆盖 `chat_stream`/`chat`/`resume`/`resume_run`）；`_call_llm` 与 `_execute_calls` 实时检查 `token` 并记账 `BudgetTracker`；检查点与 `DONE` 事件附带 `budget.snapshot()`；`guard.tripped` 按 `fail_on_loop_trip` 分流；`_guarded_run` 捕获 `BudgetExceededError` 与 `LoopTrippedError` 落盘 `RunPhase.FAILED` 并输出明确错误码。
  - `agent/factory.py`：`build_agent()` 新增 `retry_policy` 与 `default_budget` 注入参数。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 15.4 全部验收通过 |
| 实际改动文件 | `agent/execution_policy.py`（用户手写核心策略引擎）、`agent/run_control.py`、`agent/run_wait.py`、`agent/run_lifecycle.py`（切断 `AgentEvent` 循环依赖）、`agent/tools/executor.py`、`agent/engine/core.py`、`agent/factory.py` |
| 实际命令与输出 | 第 1 步：`1_retry_policy: True`、`2_budget_tracker: True \| snap: {'tokens_used': 110, 'tool_calls_used': 2, 'llm_calls_used': 0, 'max_total_tokens': 100, 'max_tool_calls': 2, 'max_llm_calls': 3}`、`3_cancel_sleep: True`<br>第 2 步 5 项联验：`1_read_retry_ok: True`、`2_write_no_retry: True`、`3_cancel_backoff: True`、`4_budget_exceeded: True`、`5_loop_trip_fail: True`<br>`py -m pytest -q` → **`78 passed in 1.25s`**<br>`py -m eval.run_eval` → **12/12 全部 `PASSED`**（轨迹召回 `100.0%`、幻觉率 `0.0%`、忠实度 `5.00/5.0`、自愈 `100.0%`、P95 `93.0 ms`） |
| 问题与修复 | ① 修复两处隐性循环依赖：`run_control/run_wait/run_lifecycle` 中的 `AgentEvent`（代修）与 `execution_policy` 中的 `RiskLevel`（用户自修）；② 首次联验时 `core.py` 的 `except BudgetExceededError`/`LoopTrippedError` 贴在 `except Exception` 之后被兜底吞掉；③ 首次回归时 `_execute_calls` 后半段 `TOOL_CALL_RESULT` 回填循环在局部替换时丢失（应用户要求代修②③，后续交付统一给出完整函数体避免半函数替换）。 |
| 掌握情况 | 已掌握只读有限指数退避（释放并发槽后再退避）、副作用禁重试与 `UNKNOWN` 语义、`RunDeadlineExceededError` 继承 `TimeoutError` 的异常捕获顺序、执行中/退避中毫秒级取消，以及 Token/调用次数预算与 `LoopGuard` 失败终态闭环 |
| 下一步 | 进入 15.5 动作回执与防重（稳定 `action_key`、回执存储与写入中断恢复对账） |
| 提交号与学习时长 | `1dc8b07`；2026-12-07 `21:30 ~ 22:32`（62 分钟） |

---

## 15.5 动作回执与防重

### 原理与模块设计

- **新增 `agent/tools/receipts.py`（纯标准库底层模块，零循环依赖）**：
  - `ActionReceiptStatus` 四态生命周期：`PENDING`（写前预占 Write-Ahead Intent）/ `SUCCEEDED` / `FAILED` / `UNKNOWN`（待核对）；
  - `validate_action_key()`（防路径穿越）、`compute_args_digest()`（规范化 JSON + `allow_nan=False` 的 SHA-256 摘要）、`build_action_key()`（按 `tenant_id`、`run_id or session_id`、`tool_name`、`args_digest` 及可选 `tool_call_id` 生成确定性 `act_<32位hex>`，跨重启与 dict 键序稳定一致）；
  - `ActionReceipt`（记录 `supports_idempotency`、`external_id`、`reconciled`、`reconcile_note`、`needs_verification`、`attempts` 及版本号校验）与 `ActionKeyConflictError`（同 `action_key` 异参拦截）；
  - `ActionReceiptStore` 协议、`InMemoryActionReceiptStore`、`JsonFileActionReceiptStore`（`asyncio.Lock` + `mkstemp`/`fsync`/`os.replace` 原子落盘，支持 `claim()` 原子预占与 `list_by_run()`）；
  - `ReconcileResult`、`ActionReconciler` 与 `reconcile_receipt()`（兼容同步/异步外部核对器，原子推进回执状态）。
- **主链路 6 文件接线（无需改动 `agent/engine/core.py`）**：
  - `agent/tools/base.py`：`ToolContext` 增加 `action_key`；`ToolSpec` / `ToolRegistry.tool()` / `ToolRegistry.add()` 增加 `supports_idempotency` 与 `reconciler`。
  - `agent/tools/contracts.py`：`ToolResult` 与 `to_record()` 增加 `action_key`、`replayed`、`supports_idempotency`。
  - `agent/tools/executor.py`：仅对副作用工具（`WRITE`/`HIGH_RISK`）且启用 `receipt_store` 时生效；写前 `token.check()` 再 `claim()`；用 `dataclasses.replace()` 隔离并发批次中各工具的 `action_key`；`_resolve_existing_receipt()` 实现 `SUCCEEDED` 直接回放、`PENDING/UNKNOWN` 自动对账、无核对器拒盲重、对账确认 `FAILED` 按 `supports_idempotency` 决定是否安全重跑；在途 `RunCancelledError`/`RunDeadlineExceededError` 先落 `UNKNOWN(interrupted)` 再重抛；单出口 `_persist_receipt()` 统一落盘（超时与临时网络故障均落 `UNKNOWN`）。
  - `agent/tools/__init__.py`、`agent/config.py`（`receipts_dir`）、`agent/factory.py`（`build_agent()` 默认注入 `JsonFileActionReceiptStore(config.receipts_dir)`，支持外部替换）。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 15.5 全部验收通过 |
| 实际改动文件 | `agent/tools/receipts.py`（用户手写核心回执与对账模块）、`agent/config.py`、`agent/tools/base.py`、`agent/tools/contracts.py`、`agent/tools/__init__.py`、`agent/tools/executor.py`、`agent/factory.py`（应用户要求代接 6 文件胶水接线） |
| 实际命令与输出 | 第 1 步：`1_key_stable: True`、`2_claim_and_conflict: True`、`3_json_restart_reconcile: True`、`4_invalid_key_blocked: True`<br>第 2 步 5 项联验：`1_timeout_reconcile_once: True`、`2_idempotency_gate: True`、`3_no_reconciler_guard: True`、`4_cancel_then_reconcile: True`、`5_conflict_and_agent: True`<br>`py -m pytest -q` → **`78 passed in 1.44s`**<br>`py -m eval.run_eval` → **12/12 全部 `PASSED`**（轨迹召回 `100.0%`、幻觉率 `0.0%`、忠实度 `5.00/5.0`、自愈 `100.0%`、P95 `108.2 ms`） |
| 问题与修复 | 无代码缺陷，第 1 步与第 2 步均一次全绿；`22:40–23:25` 休息间隔未计入时长 |
| 掌握情况 | 已掌握写前预占（Write-Ahead Intent）、确定性 `action_key` 与 `args_digest` 防篡改、并发批次隔离 `ToolContext.action_key`、超时/取消中断后跨重启对账收敛为一次可见写入，以及外部幂等能力 `supports_idempotency` 的显式门禁表达 |
| 下一步 | 进入 15.6 工具策略联验（补齐阶段 15 综合回归测试套件并验收全阶段收官） |
| 提交号与学习时长 | `ae80430`；2026-12-07 `22:34 ~ 22:40` + `23:25 ~ 23:27`（8 分钟，`22:40–23:25` 间隔未计入） |

---

## 15.6 工具策略联验（阶段 15 收官）

### 原理与测试覆盖

- **新增 `tests/test_tool_policies.py`（14 项离线自动化测试）**，将 15.1–15.5 全部核心不变量固化进长期 `pytest` 回归基线（**78 → 92 passed**）：
  - **15.1 结构化契约（3 项）**：`test_invalid_arguments_and_unknown_tool_contracts`、`test_output_contract_validation_and_nan_rejection`、`test_timeout_split_and_task_outcome_bridge`（验证 `sync_thread=True` 与 `TaskOutcome.NEEDS_VERIFICATION` 回传）。
  - **15.2 双门禁授权（2 项）**：`test_visibility_and_direct_execution_share_policy`、`test_approval_resume_rechecks_revoked_permission`（验证审批挂起期间撤权后恢复仍被拦死且沙箱文件未创建）。
  - **15.3 数据发送策略（3 项）**：`test_tool_egress_redacts_and_blocks_without_mutating_input`、`test_llm_egress_primary_fallback_and_engine_block`、`test_data_policy_evaluation_purpose_isolated`。
  - **15.4 重试、预算和中断（3 项）**：`test_read_only_retries_transient_while_write_never_retries`、`test_cancel_interrupts_backoff_and_deadline_tightens_timeout`、`test_budgets_and_loop_trip_produce_explicit_failed_runs`（覆盖 Token / 工具调用 / LLM 调用三类预算与 `fail_on_loop_trip=True`）。
  - **15.5 动作回执与防重（2 项）**：`test_write_timeout_cross_restart_reconcile_preserves_once_write`（含在途取消后对账收敛）、`test_idempotency_gate_missing_reconciler_and_key_conflict`。
  - **15.6 综合证据闭环（1 项）**：`test_end_to_end_evidence_distinguishes_executed_rejected_and_unknown`（同一次 `Agent` 运行同时挂载 5 层策略，从调用计数、Trace Span、持久化回执与 `tool_results` 准确区分“已执行 / 已拒绝 / 待核对”，且被拒绝与只读调用不生成副作用回执）。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 15.6 全部验收通过，**阶段 15 全线收官** |
| 实际改动文件 | `tests/test_tool_policies.py`（新增 14 项阶段 15 综合离线回归测试） |
| 实际命令与输出 | `py -m pytest -q` → **`92 passed in 2.22s`**（原有 78 + 新增 14）<br>`py -m eval.run_eval` → **12/12 全部 `PASSED`**（轨迹召回 `100.0%`、幻觉率 `0.0%`、忠实度 `5.00/5.0`、自愈 `100.0%`、P95 `91.6 ms`） |
| 问题与修复 | 无代码缺陷，14 项新增测试与 78 项既有测试、12 条离线回放一次全绿；另撤销了上次并发重试在 `agent/config.py` 留下的未提交重复 `receipts_dir` 属性 |
| 掌握情况 | 已形成完整的企业级工具治理流水线与可追溯证据闭环，对非法入参/输出、读写超时分流、双门禁授权、四路外发脱敏/拦截、只读重试/预算/取消与副作用预占对账均具备自动化回归保障 |
| 下一步 | 进入 **阶段 16.1 Agent 定义与配置版本** |
| 提交号与学习时长 | `study(stage-15.6)`；2026-12-07 `23:39 ~ 23:41` + `23:51 ~ 23:53`（4 分钟，`23:41–23:51` 间隔未计入） |

## 交给下一次会话

- **阶段 15（15.1 `b3f2ce8`、15.2 `f5d1237`、15.3 `9dee0bc`、15.4 `1dc8b07`、15.5 `ae80430`、15.6 `study(stage-15.6)`）已 100% 验收收官并推送**！全量回归基线升级为 **`92 passed`** + **`12/12 eval PASSED`**。
- 下次直接进入 **阶段 16（Agent 定义、上下文与编排）→ 16.1 Agent 定义与配置版本**，沿用 `build_agent()` 注入能力，独立声明模型、工具、输入输出与策略，让两个不同 Agent 共用同一内核并保存配置版本。
- 讲解复盘偏好：按 **“① 单独抽出模块原貌 → ② 本节作用（前后对比） → ③ 逐文件具体改动”** 三段式结构复盘；代码交付一次给完整模块/完整函数（不给半个函数片段）。
