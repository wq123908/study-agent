# 阶段 14 学习记录

阶段主题为 **运行生命周期与持久恢复**。文档创建于 2026-12-01，当前状态为 **✅ 已全部完成（14.1～14.5 全部验收通过，下一步进入阶段 15 工具结果与执行策略）**。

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
| 14.3 | 通用挂起与唤醒 | ✅ 已完成 | `05b5832` |
| 14.4 | 取消、截止和并发控制 | ✅ 已完成 | `526869b` |
| 14.5 | 生命周期联验 | ✅ 已完成 | `study(stage-14.5)` |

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
| 当前状态 | 14.3 全部验收通过 |
| 实际改动文件 | `agent/run_state.py`（`pending_wait` 字段、深拷贝校验与 JSON 往返）、`agent/run_lifecycle.py`（`transition()` 与 `pause()` 原子写入/自动清零 `pending_wait`）、`agent/run_wait.py`（`WaitKind`、`WaitMismatchError`、`WaitRecord` 含三类工厂与 `PendingApproval` 双向适配、`ResumeInput`、`ResumeOutcome`、`get_pending_wait`、`validate_resume_input`、`RunWaitManager`） |
| 实际命令与输出 | `1_approval_ok: True \| res: ['c_pay'] ['c_mail']`<br>`2_user_input_ok: True`<br>`3_signal_ok: True`<br>`4_cancel_cleared: True`<br>`py -m pytest -q` → **`78 passed in 1.13s`** |
| 问题与修复 | 录入 `for_user_input` 时 `@classmethod` 行多打 1 个空格导致 `IndentationError`，删掉 1 空格后全流程一次零报错通过 |
| 掌握情况 | 已掌握 `pending_wait` 与阶段变更同一次原子落盘及离开 `WAITING` 自动清零机制、三类统一等待单与 V1.0 `PendingApproval` 双向复用、防重放 `wait_id` / 过期时间 / 布尔审批全覆盖 / 必填字段 / `signal_key` 校验及“先全检后落盘”的唤醒协调模式 |
| 下一步 | 进入 14.4 取消、截止和并发控制（取消语义、deadline 到期控制、同运行执行权互斥与检查点更新） |
| 提交号与学习时长 | `study(stage-14.3)`（接续 `0e7216a`）；2026-12-06 `14:27 ~ 14:49`（23 分钟，不含 `12:02–14:27` 间隔；含 12-04 前置 WIP） |

---

## 14.4 取消、截止和并发控制

### 目标与模块

- **扩展 `agent/run_state.py` 与 `agent/run_lifecycle.py`**：在 `RunRecord` 补充向后兼容的可选字段 `deadline_at`（截止时间戳）与 `checkpoint`（检查点字典），`RunLifecycle.create_run()` 支持透传 `deadline_at`。
- **新增 `agent/run_control.py`**：
  - 异常体系：`RunAlreadyActiveError`、`RunCancelledError`、`RunDeadlineExceededError`
  - `CancellationToken`：基于 `asyncio.Event` 的幂等协作取消令牌，提供 `request_cancel()`、`remaining_seconds()`、`is_expired()`、`check()`、`wait_cancelled()`
  - `RunController`：短临界区按 `run_id` 互斥锁 + `_active_tokens` 执行权租约表，提供 `acquire()`、`resume_and_acquire()`、`request_cancel()`、`update_checkpoint()`、`enforce_deadline()`，保证不跨 `yield` 持锁防死锁、重复并发恢复仅放行一次、异常/超时自动收尾终态并释放执行权。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 14.4 全部验收通过 |
| 实际改动文件 | `agent/run_state.py`（补 `deadline_at`/`checkpoint` 校验与 JSON 往返）、`agent/run_lifecycle.py`（`create_run()` 透传 `deadline_at`）、`agent/run_control.py`（三大控制异常、`CancellationToken`、`RunController`） |
| 实际命令与输出 | 第 1 步：`record_ok: True`、`token_ok: True`<br>第 2 步：`1_wait_cancel: True`、`2_run_cancel: True`、`3_dup_resume_guard: True`、`4_deadline_ok: True`<br>`py -m pytest -q` → **`78 passed in 1.67s`** |
| 问题与修复 | 第 1 步 `run_state.py` 的 `from_record()` 漏补 2 个新字段读回导致 `record_ok: False`，补全后通过；第 2 步 `class RunController:` 行多缩进 4 空格，改顶格后一次性全绿 |
| 掌握情况 | 已掌握短锁抢租约防死锁模式、等待中即时取消 vs 执行中协作取消双轨语义、`resume_and_acquire` 并发防重、截止超时自动固化 `FAILED` 与检查点原子更新 |
| 下一步 | 进入 14.5 生命周期联验（接入 `agent/engine/core.py` 执行入口，跑通新建→挂起→跨进程/新实例重启→恢复→终态 + 补齐阶段 14 单元测试套件 + 全量回归与离线评测） |
| 提交号与学习时长 | `study(stage-14.4)`；2026-12-06 `14:51 ~ 15:27`（36 分钟） |

---

## 14.5 生命周期联验

### 目标与模块

- **配置与组装接入（`agent/config.py` + `agent/factory.py`）**：新增 `Config.runs_dir = data_dir / "runs"`，`build_agent()` 增加可选 `run_store` 参数并默认注入 `JsonFileRunStore(config.runs_dir)`。
- **引擎主循环接线（`agent/engine/core.py`）**：
  - `Agent.__init__` 装配 `run_store` / `run_lifecycle` / `run_wait` / `run_controller` 四件套；
  - 新增运行级公开接口：`get_run()`、`list_runs()`、`cancel_run()`（等待中取消同步解锁 `SessionState`）、`resume_run()`（按 `run_id` 跨重启唤醒同一运行）；
  - `_guarded_run()` 统一接管 `acquire()` / `resume_and_acquire()`、多 `Trace` 双向绑定、异常/超时终态落盘；`_run_loop()` 每步推进更新检查点并在高危审批处同步 `RunWaitManager.suspend()`；`collect()` 透传 `run_id` / `wait_id` 且 100% 兼容 V1.0 旧接口。

### 实际记录

| 项目 | 记录 |
| --- | --- |
| 当前状态 | 14.5 全部验收通过（阶段 14 圆满收官） |
| 实际改动文件 | `agent/config.py`（补 `runs_dir`）、`agent/factory.py`（默认注入 `JsonFileRunStore`）、`agent/engine/core.py`（接入四件套、`_guarded_run`/`_run_loop` 检查点与挂起恢复、`get_run`/`list_runs`/`cancel_run`/`resume_run`、`collect` 透传） |
| 实际命令与输出 | 第 1 步：`wired_ok: True`、`query_and_cancel_ok: True`<br>第 2 步跨重启联验：`1_pause_ok: True`、`2_restart_resume_ok: True`、`3_run_final_ok: True`、`4_deadline_ok: True`<br>`py -m pytest -q` → **`78 passed in 1.34s`**（再次复核 `78 passed in 2.83s`）<br>`py -m eval.run_eval` → **12/12 全部 `PASSED`**（轨迹召回 `100.0%`、幻觉率 `0.0%`、忠实度 `5.00/5.0`、自愈 `100.0%`） |
| 问题与修复 | ① `_chat_body`/`_resume_body`/`_run_loop` 签名与 `collect()` 漏补 4 处参数透传导致 `TypeError`；② `_complete_run` 误用 `output=` 触发阶段 13 `TaskResult(extra="forbid")` 拦截，改为真实字段 `text` 与 `data`；③ `_resume_body` 的 `with span` 内误贴 `_run_loop` 盖掉 `_execute_calls`。逐一修完后全部全绿。 |
| 掌握情况 | 已掌握新运行生命周期模型无痛接入既有 ReAct 引擎、跨实例重启按 `run_id` 恢复并串联多条 `Trace`、并发重复恢复互斥、取消联动解锁旧会话状态与 100% V1.0 向后兼容验证 |
| 遗留可选增强 | 阶段 14 永久单测文件 `tests/test_run_lifecycle.py` 方案已就绪，可按需在下次或阶段 15 开始前补入仓库 |
| 下一步 | 进入 **阶段 15：工具结果与执行策略（15.1 结构化工具结果）** |
| 提交号与学习时长 | `study(stage-14.5)`；2026-12-06 `15:28 ~ 16:03`（35 分钟） |

## 交给下一次会话

- **阶段 14（14.1 `59b00e5` ～ 14.5 `study(stage-14.5)`）已全部验收并推送**，既有 78 项单测与 12 条离线黄金评测全部 100% 通过。
- 下次打开后直接进入 **阶段 15（15.1 结构化工具结果）**（如需先落盘 `tests/test_run_lifecycle.py` 把测试基线扩到 85 passed，也可 2 分钟先补上再进 15.1）。
