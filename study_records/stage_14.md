# 阶段 14 学习记录

阶段主题为 **运行生命周期与持久恢复**。文档创建于 2026-12-01，当前状态为 **🔄 进行中（14.1～14.2 已验收通过；14.3 通用挂起与唤醒已保存 WIP 进度）**。

## 目标与全局位置

阶段 13 定义了 `RunRecord`、`TaskRequest`、`TaskResult` 三份纯数据契约；但目前这些对象还只活在内存变量里，进程重启就会丢失，且缺少合法的状态流转、统一挂起唤醒和并发防重。

```text
阶段 13 数据契约（RunRecord / TaskRequest / TaskResult）
    ↓
14.1 运行状态存储（agent/run_store.py）        ← 内存 + 本地原子 JSON 落盘、版本与未知 ID 处理
    ↓
14.2 状态转移与事件关联                         ← CREATED/RUNNING/WAITING/终态 合法转移 + run_id↔trace_id
    ↓
14.3 通用挂起与唤醒                             ← 统一等待记录（审批 / 补输入 / 外部信号），复用 HITL
    ↓
14.4 取消、截止和并发控制                       ← 取消语义、deadline、执行权互斥与检查点更新
    ↓
14.5 生命周期联验                               ← 接入执行入口，跑通 新建→挂起→重启→恢复→终态 + 旧回归
```

## 环节进度

| 环节 | 主题 | 状态 | 实际提交 |
| --- | --- | --- | --- |
| 14.1 | 运行状态存储 | ✅ 已完成 | `59b00e5` |
| 14.2 | 状态转移与事件关联 | ✅ 已完成 | `927dce1` |
| 14.3 | 通用挂起与唤醒 | 🔄 进行中（WIP） | `wip(stage-14.3)` |
| 14.4 | 取消、截止和并发控制 | ⏳ 待开始 | 待提交 |
| 14.5 | 生命周期联验 | ⏳ 待开始 | 待提交 |

---

## 14.1 运行状态存储

### 原理与已有代码复用

- **复用对象**：直接复用阶段 10.2 `agent/memory/store.py` 的存储协议与原子写盘模式（`Protocol` + `InMemory` + `JsonFile` + `mkstemp` + `os.replace` + `asyncio.to_thread` + ID 正则防穿越）。
- **与 `SessionStore` 的分工**：
  - `SessionStore`（`data/sessions/<session_id>.json`）存对话历史、L2 摘要与旧审批状态；
  - `RunStore`（`data/runs/<run_id>.json`）按 `run_id` 独立存每一次运行的 `RunRecord`，并支持按 `session_id` 反查该会话下的全部运行。
- **关键健壮性边界**：
  1. **防路径穿越**：校验 `run_id` 与 `session_id` 格式（仅允许字母/数字/下划线/短横线，1~64 位）。
  2. **未知 ID 明确语义**：`load(run_id)` 返回 `None`（适合探测），`get(run_id)` 抛出 `RunNotFoundError`（适合必须存在的恢复路径）。
  3. **记录版本控制**：读取时严格核对 `version == RUN_RECORD_VERSION`；遇到未来版本或缺失版本抛出 `UnsupportedRunVersionError`，绝不静默误解析。
  4. **损坏/篡改检测**：损坏 JSON、缺失核心字段、或文件内容 `run_id` 与目标 ID 不一致时抛出 `RunRecordCorruptedError`。
  5. **深拷贝隔离**：`InMemoryRunStore` 与 `JsonFileRunStore` 行为一致，外部修改对象不会污染存储内部状态。

### 建议模块

新增 `agent/run_store.py`，包含：
- 异常体系：`InvalidRunIdError`、`RunStoreError`、`RunNotFoundError`、`UnsupportedRunVersionError`、`RunRecordCorruptedError`
- 校验与反序列化：`validate_run_id()`、`_deserialize_run_record()`
- 协议与双实现：`RunStore`、`InMemoryRunStore`、`JsonFileRunStore`

### 预期验收

- `InMemoryRunStore` 与 `JsonFileRunStore` 均可完成 `save` / `load` / `get` / `delete` / `list_ids` / `list_by_session`，且读写对象互不污染。
- **跨进程持久恢复**：进程 A 写入运行记录并退出，全新子进程 B 独立加载同一目录，准确读回原 `run_id`、`session_id`、`phase`、`created_at`、`updated_at` 与 `version`。
- **未知 ID 处理**：`load("run_unknown")` 返回 `None`，`get("run_unknown")` 抛出 `RunNotFoundError`，非法 ID（如 `../escape`）抛出 `InvalidRunIdError`。
- **版本与损坏处理**：磁盘文件为 `version: 99` 时抛出 `UnsupportedRunVersionError`；JSON 语法损坏或 `run_id` 被调包时抛出 `RunRecordCorruptedError`。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 14.1 全部验收通过 |
| 实际改动文件 | `agent/run_store.py`（异常体系、`validate_run_id`、`_serialize_run_record`/`_deserialize_run_record`、`RunStore` 协议、`InMemoryRunStore`、`JsonFileRunStore`） |
| 实际命令与输出 | `1_mem_ok: True \| sess_a_order: True \| unknown_is_none: True`<br>`2_cross_process_exact: True \| phase: WAITING \| version: 1`<br>`3_errors_caught: ['unknown_id', 'path_traversal', 'future_version', 'corrupt_json', 'swapped_id']`<br>`4_delete_ok: True \| still_has_r3: True` |
| 问题与修复 | 无，273 行一次性零报错通过 |
| 掌握情况 | 已掌握 `RunStore` 与 `SessionStore` 边界分离、原子写盘、跨进程恢复、`load` vs `get` 未知 ID 双语义及版本/损坏/调包校验 |
| 下一步 | 进入 14.2 状态转移与事件关联（扩展 `agent/run_state.py` + 新增 `agent/run_lifecycle.py`） |
| 提交号与学习时长 | `study(stage-14.1)`；2026-12-01 `15:46 ~ 16:12`（26 分钟） |

---

## 14.2 状态转移与事件关联

### 目标与模块

- **扩展 `agent/run_state.py`**：为 `RunRecord` 补充向后兼容的可选持久化字段 `trace_ids`、`finished_at`、`result`，以及 `is_terminal` / `latest_trace_id` 只读属性（无循环依赖，兼容既有 v1 存档与全部测试）。
- **新增 `agent/run_lifecycle.py`**：
  - `ALLOWED_PHASE_TRANSITIONS`、`TERMINAL_PHASES`、`can_transition()`、`InvalidPhaseTransitionError`
  - `bind_trace()` / `start_run_trace()`：双向关联 `run_id` ↔ `Trace`（单次 `run_id` 支持跨挂起恢复关联多条 `trace_id`）
  - `RUN_PHASE_CHANGED` 与 `phase_changed_event()`：每次合法状态转移生成标准化 `AgentEvent`
  - `RunLifecycle`：基于 `RunStore` 统一驱动 `create_run` / `transition` / `start` / `pause` / `complete` / `fail` / `cancel`，保证终态必有稳定 `TaskResult` 且终态后不可再变更。

### 预期验收

- 合法链路 `CREATED → RUNNING → WAITING → RUNNING → COMPLETED` 全部通过并生成对应 `run_phase_changed` 事件。
- 跨两次执行（首次运行 + 恢复运行）的 2 条 `Trace` 均挂上 `trace.attributes["run_id"]`，且 `record.trace_ids` 按序保留两条 `trace_id`。
- 终态结果稳定：进入 `COMPLETED` / `FAILED` / `CANCELLED` 必须携带匹配的 `TaskResult` 并持久化读回一致；终态后再尝试任何转移均抛 `InvalidPhaseTransitionError` 且原结果不变。
- 非法跳转（`CREATED → COMPLETED`、`CREATED → WAITING`、`WAITING → COMPLETED`、终态再流转、终态缺结果、结果与阶段矛盾）全部被拒绝。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 14.2 全部验收通过 |
| 实际改动文件 | `agent/run_state.py`（补 `finished_at`/`trace_ids`/`result` 与 `is_terminal`/`latest_trace_id`）、`agent/run_lifecycle.py`（状态转移白名单、`InvalidPhaseTransitionError`、`bind_trace`/`start_run_trace`、`phase_changed_event`、`RunLifecycle`） |
| 实际命令与输出 | `1_flow_ok: True \| phases: ['CREATED->RUNNING', 'RUNNING->WAITING', 'WAITING->RUNNING', 'RUNNING->COMPLETED'] \| traces_linked: True \| result_exact: True`<br>`2_guards_ok: ['terminal_locked', 'created_to_completed', 'created_to_waiting', 'missing_terminal_result', 'phase_result_mismatch', 'waiting_to_completed'] \| terminal_unchanged: True`<br>`3_cancel_and_fail_ok: True \| fail_code: init_failed`<br>`py -m pytest -q` → **`78 passed in 2.28s`** |
| 问题与修复 | 首次修改 `agent/run_state.py` 时误删 `_require_timestamp()` 导致 5 项单测 `NameError`；补回函数后全量验证与 78 项单测一次通过 |
| 掌握情况 | 已掌握受控状态机转移表、单运行多 Trace 双向关联、终态 `TaskResult` 强约束锁定与事件标准化生成 |
| 下一步 | 进入 14.3 通用挂起与唤醒（`agent/run_wait.py` + `pending_wait` 原子持久化支持） |
| 提交号与学习时长 | `927dce1`；2026-12-01 `16:12 ~ 16:43`（31 分钟） |

---

## 14.3 通用挂起与唤醒

### 目标与模块

- **小幅补充 `agent/run_state.py` 与 `agent/run_lifecycle.py`**：在 `RunRecord` 增加可选字段 `pending_wait`，并在 `RunLifecycle.transition()` 中与阶段变更**同一次原子落盘**（进入 `WAITING` 写入 `pending_wait`，离开 `WAITING` 自动清空），杜绝半提交脏状态。
- **新增 `agent/run_wait.py`**：
  - `WaitKind`（`APPROVAL` / `USER_INPUT` / `EXTERNAL_SIGNAL`）
  - `WaitRecord`（含稳定 `wait_id`、JSON 往返、以及与 V1.0 `PendingApproval` 的双向适配 `from_pending_approval` / `to_pending_approval`）
  - `ResumeInput`、`WaitMismatchError`、`validate_resume_input()`（严格校验 `wait_id`、等待类型与各类续跑参数）
  - `RunWaitManager`（`suspend()` / `resume()`，校验失败不修改存储状态，成功后原子切回 `RUNNING` 并清空 `pending_wait`）

### 预期验收

- 审批等待：通过 `WaitRecord.from_pending_approval()` 挂起落盘后，读回可无损还原 `PendingApproval`；漏审批或传错类型均抛 `WaitMismatchError` 且保持 `WAITING`；合法审批唤醒同一 `run_id` 并返回 `approved`/`rejected` 清单。
- 补输入等待：缺失必填字段被拒绝；补齐必填字段后成功唤醒同一 `run_id`。
- 外部信号等待：`signal_key` 或 `wait_id` 不匹配被拒绝；匹配后成功唤醒并透传回执数据。
- 等待中取消自动清空 `pending_wait`，且既有 78 项单测继续全绿。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 🔄 进行中（2026-12-04 下班前 WIP 存档，尚未完成验收） |
| 实际改动文件 | `agent/run_state.py`（`pending_wait` 4 处已补齐）、`agent/run_lifecycle.py`（`transition()` 已补 `pending_wait`，`pause()` 尚待透传）、`agent/run_wait.py`（已写至第 137 行 `WaitRecord.to_pending_approval()`） |
| 实际命令与输出 | `imports_ok: True`；`py -m pytest -q` → **`78 passed in 2.40s`**（基线未破坏） |
| 问题与修复 | 暂无报错；14.3 剩余待补：`run_lifecycle.py` 的 `pause()` 透传 `pending_wait`，以及 `run_wait.py` 后半段（`for_user_input`、`for_external_signal`、`to_record`/`from_record`、`ResumeInput`、`validate_resume_input`、`get_pending_wait`、`ResumeOutcome`、`RunWaitManager`）与 4 项验收 |
| 掌握情况 | 待 14.3 验收完成后补充 |
| 下一步 | 补全 `run_lifecycle.py` 的 `pause()` 与 `run_wait.py` 后半段并跑 14.3 验收 |
| 提交号与学习时长 | `wip(stage-14.3)`；2026-12-04 中途零散编码（未精确计时，待 14.3 完结时按实际口述补录） |

## 交给下一次会话

- **14.1（`59b00e5`）与 14.2（`927dce1`）已全部验收**，**14.3 已保存 WIP 检查点**并推送 `origin/main`（78 passed）。
- 下次打开后直接接续 **14.3 通用挂起与唤醒** 剩余部分：
  1. `agent/run_lifecycle.py` 第 266 行 `pause()` 补 `pending_wait` 参数并透传给 `self.transition(...)`；
  2. `agent/run_wait.py` 从第 137 行接着补写 `for_user_input` / `for_external_signal` / `to_record` / `from_record`、`ResumeInput`、`validate_resume_input`、`get_pending_wait`、`ResumeOutcome`、`RunWaitManager`；
  3. 跑完 14.3 的 4 项验收 + `py -m pytest -q`，再正式结算提交 `study(stage-14.3)`。
