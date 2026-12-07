# 阶段 15 学习记录

阶段主题为 **工具结果与执行策略**。文档创建于 2026-12-07，当前状态为 **🔄 进行中（15.1 已验收通过，下一步进入 15.2 执行上下文与授权）**。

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
| 15.1 | 结构化工具结果 | ✅ 已完成 | `study(stage-15.1)` |
| 15.2 | 执行上下文与授权 | ⏳ 待开始 | 待提交 |
| 15.3 | 数据发送策略 | ⏳ 待开始 | 待提交 |
| 15.4 | 重试、预算和中断 | ⏳ 待开始 | 待提交 |
| 15.5 | 动作回执与防重 | ⏳ 待开始 | 待提交 |
| 15.6 | 工具策略联验 | ⏳ 待开始 | 待提交 |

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
| 提交号与学习时长 | `study(stage-15.1)`；2026-12-07 `09:44 ~ 10:28`（44 分钟） |
