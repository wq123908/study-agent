# 阶段 16 学习记录

阶段主题为 **Agent 定义、上下文与编排**。文档创建于 2026-12-08，当前状态为 **🔄 进行中（16.1–16.2 已完成，下一步进入 16.3 上下文与知识接口）**。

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
| 16.2 | 模型能力匹配 | ✅ 已完成 | `study(stage-16.2)` |
| 16.3 | 上下文与知识接口 | ⏳ 待开始 | 待提交 |
| 16.4 | 通用扩展点 | ⏳ 待开始 | 待提交 |
| 16.5 | Workflow 与 ReAct 组合 | ⏳ 待开始 | 待提交 |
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
| 提交号与学习时长 | `study(stage-16.2)`；2026-12-08 预习 `13:08 ~ 13:20`（12m）+ 编码验收 `13:20 ~ 13:30`（10m） |
