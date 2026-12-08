# V2.5 升级策略与课程规划（阶段 19–24）

> **文档准备日期**：2026-12-08（Asia/Shanghai）
> **文档状态**：📋 **远期升级策略（全部已规划，尚未开始）**
> **前置基线**：须在 **V2.0（阶段 13–18）全部验收通过并归档 `codex/v2.0`** 后启动。当前学习主线与最新接续点以 [学习索引](README.md) 与 [课程大纲](curriculum.md) 为准。

---

## 一、定位与版本边界

| 版本 | 核心定位 | 运行形态 | 对外依赖特征 |
| :--- | :--- | :--- | :--- |
| **基础版（阶段 1–8）** | 教学级 ReAct 最小闭环 | 单机 CLI 脚本 | OpenAI 兼容 SDK + 本地 JSON |
| **V1.0（阶段 9–12）** | 单机异步运行时与 Web 工作台 | 单进程 CLI / FastAPI SSE | 轻量纯 Python 依赖 |
| **V2.0（阶段 13–18）** | **通用 Agent 内核**（契约、持久生命周期、工具治理、编排、质量证据、统一接入） | 单机可验证内核 | 零重型中间件，所有外部能力抽象为 `Protocol` 插座 |
| **V2.5（阶段 19–24）** | **通用框架最终目标版本**（生态外设 + 多实例生产基建 + 上线治理） | 可按规模从单机平滑升至多 Worker 生产集群 | 可选扩展包分层安装，按业务与部署规模启用 |
| **V3（业务仿真）** | 垂直行业落地验证（如 [冷链规划档案](coldchain_agent/README.md)） | 复用 V2.0 内核 + 所需 V2.5 组件 | 仅承载业务规则、领域工具、知识库与业务评测集 |

一句话概括：**V2.0 负责把“标准插座”焊死在单机内核上；V2.5 负责往这些插座里按需插入“外部生态组件”与“多实例生产底座”，使框架在内核能力、外部对接与生产运维三个维度达到可上线标准。**

---

## 二、核心升级原则

1. **零破坏扩展**：V2.5 组件通过实现 V2.0 的 `Protocol` 接口、扩展点（Hook）或 `Step` 积木接入，**不推翻、不重写 V2.0 内核语义**，V1.0 / V2.0 既有离线回归基线持续保持全绿。
2. **可选依赖分层**：重型依赖（MCP SDK、向量库、Embedding/OCR、PostgreSQL/Redis、OpenTelemetry）全部以可选 extras 隔离，未安装扩展包时核心框架仍可零报错启动与测试。
3. **离线可验优先**：每一节新组件均先以本地 Mock / 内存替身 / 临时目录完成确定性离线验收，再提供对接真实外部服务的集成验证入口（沿用 `eval.run_eval` 离线与 `--live` 分离思路）。
4. **按需渐进启用**：V2.5 是“组件超市”而非强制全装的巨石服务；个人/小团队可只启用单机 + MCP + 混合 RAG，生产集群再切换 PG/Redis、队列与多 Worker。
5. **安全默认保守**：外部接入的 MCP 工具、远程 A2A Agent、定时触发任务默认遵循最小权限、默认不信任为只读、外发与解析文本统一走 `DataEgressPolicy` 脱敏。

---

## 三、目标架构全景

```text
┌────────────────────────────────────────────────────────────────────────────┐
│                           V3 业务应用层（如冷链定责赔付）                      │
│              领域 AgentSpec · 技能包 · 业务 Workflow · 行业评测集             │
└────────────────────────────────────┬───────────────────────────────────────┘
                                     ▼
┌────────────────────────────────────────────────────────────────────────────┐
│                    V2.5 生态与触发扩展层（按任务可选启用）                     │
│  [19] MCP 客户端与沙箱  [20] 混合 RAG 与多模态  [21] 规划/待办/技能包          │
│  [22] A2A 与多 Agent 协作                 [23] 定时调度与 Webhook 事件触发    │
└────────────────────────────────────┬───────────────────────────────────────┘
                                     ▼（仅通过 V2.0 标准 Protocol / Hook / Step）
┌────────────────────────────────────────────────────────────────────────────┐
│                       V2.0 通用 Agent 内核（稳定层）                         │
│  TaskRequest / RunRecord / TaskResult · RunLifecycle / Wait / Control      │
│  ToolExecutor / Policy / DataPolicy / Retry&Budget / ActionReceipt         │
│  AgentSpec / ModelCapabilities / Knowledge / Hook / Workflow / Eval&Audit  │
│  Python Runtime · FastAPI SSE · CLI · Web 工作台                            │
└────────────────────────────────────┬───────────────────────────────────────┘
                                     ▼（按部署规模替换实现）
┌────────────────────────────────────────────────────────────────────────────┐
│                   V2.5 共享服务与生产治理层（阶段 24）                        │
│  PostgreSQL / Redis 存储 · 分布式租约锁 · 异步队列与多 Worker · Pub/Sub SSE   │
│  多租户隔离/限流/配额 · OTel/Prometheus · 灰度回滚 & Kill Switch · 备份灾备   │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## 四、V2.0 现有模块与插座的复用关系

> 下表标注了每个 V2.0 接口当前的落地状态，避免混淆“已有代码”与“待 V2.0 后半段完成的接口”。

| V2.0 模块 / 契约 | 当前状态 | V2.5 的接续与替换方式 |
| :--- | :---: | :--- |
| `agent/task.py`（`TaskRequest`） | ✅ 已落地 | 定时调度器与 Webhook 触发器统一产出标准 `TaskRequest`；多模态附件经 `metadata`/输入字段引用 `ArtifactRef`。 |
| `agent/result.py`（`TaskResult`、`ArtifactRef`） | ✅ 已落地 | 阶段 20 为 `ArtifactRef` 补齐真实 `ArtifactStore`（本地/对象存储）与鉴权读取，避免 Base64 膨胀会话 JSON。 |
| `agent/run_state.py`（`RunRecord.checkpoint`） | ✅ 已落地 | 持久化阶段 21 的 `Plan`/`TodoItem` 状态及多 Worker 接管恢复点。 |
| `agent/run_store.py`（`RunStore`） | ✅ 已落地 | 阶段 24 新增 `PostgresRunStore`（带 `version` 乐观锁与索引），替换默认 `JsonFileRunStore`。 |
| `agent/run_wait.py`（`WaitKind.EXTERNAL_SIGNAL`） | ✅ 已落地 | 承载阶段 22 远程 A2A 长任务回调与阶段 23 外部 Webhook 异步唤醒。 |
| `agent/run_control.py`（`RunController`、`CancellationToken`） | ✅ 已落地 | 阶段 24 将单进程锁替换为分布式 TTL 租约锁 + 心跳续租 + fencing token；取消令牌跨 A2A/子任务传播。 |
| `agent/tools/base.py` & `executor.py` | ✅ 已落地 | 阶段 19 `MCPToolAdapter` 将远端工具注册为 `ToolSpec`，继续复用入参/出参校验、并发限流与超时分流。 |
| `agent/tools/policy.py`（`ToolPolicy`） | ✅ 已落地 | 统一管制 MCP 工具、远程 Agent、技能包工具与定时服务账号权限；支持 Kill Switch 动态拒绝。 |
| `agent/data_policy.py`（`DataEgressPolicy`） | ✅ 已落地 | 覆盖 MCP 外发参数、A2A 跨服务报文、多模态解析后文本、Embedding 请求与 OTel 导出脱敏。 |
| `agent/tools/receipts.py`（`ActionReceiptStore`） | ✅ 已落地 | 阶段 24 新增 `PostgresActionReceiptStore`（`action_key` 唯一约束），保证多 Worker 下仅一次可见写入。 |
| `agent/agent_spec.py`（`AgentSpec`、`AgentCatalog`） | ✅ 已落地 | 阶段 21 技能包与阶段 24 灰度发布/回滚直接依托 `(agent_id, version)` 与 `config_hash` 指纹。 |
| `agent/llm/capabilities.py`（`ModelProfile`） | ✅ 已落地 | 通过预留的 `extra_capabilities` 扩展 `vision` / `audio` / `embedding` 等多模态能力校验。 |
| `agent/memory/knowledge.py`（`KnowledgeStore`、`select_knowledge`） | ✅ 已落地 | 阶段 20 实现 `HybridKnowledgeStore`（BM25 + 向量 + Rerank），严格保留 `scope → revoked → expired → budget` 治理顺序。 |
| `agent/memory/store.py`（`SessionStore`） | ✅ 已落地 | 阶段 24 新增 PostgreSQL / Redis 共享会话存储，替换单机 `JsonFileSessionStore`。 |
| `agent/observability/tracer.py`（`TraceExporter`） | ✅ 已落地 | 阶段 24 新增 `OtelTraceExporter` 与指标收集器，对接 OpenTelemetry / Langfuse / Prometheus。 |
| 通用扩展点（Hook，`agent/hooks.py`） | ✅ 已落地 | 挂载内容安全/防注入护栏、租户配额扣减、动态 Kill Switch 与在线评测回调。 |
| Workflow 与 `Step` 编排 | 🔄 16.5 进行中 | 阶段 21 规划执行器与阶段 22 `Router`/`Supervisor`/`Maker-Checker` 协作模板的直接底座。 |
| `SuccessCriteria` / 评测与审计 | ⏳ 待阶段 17 | 约束阶段 21 Todo 完成核验；阶段 24 将评测与审计存储迁入共享数据库。 |
| `AgentRuntime` / V2.0 HTTP API | ⏳ 待阶段 18 | 阶段 23 触发器与阶段 24 API 网关/Worker 解耦的统一任务提交与 `/v1/runs/{run_id}/resume` 入口。 |

---

## 五、分档启用策略与 V3 衔接

V2.5 不要求在进入 V3 前一次性全量做完，按 **工程收益、复杂度与 V3 冷链依赖度** 分为三档：

| 优先级 | 包含阶段 | 定位说明 | V3 冷链仿真需求 |
| :---: | :--- | :--- | :---: |
| **P0 · 生态核心** | **阶段 19**（MCP 客户端）<br>**阶段 20**（混合 RAG + 多模态 `ArtifactRef`） | 补齐真实业务工具接入、语义+条款级知识检索与图文单据理解，是企业级 Agent 最核心的外部能力。 | **强依赖**（WMS/ERP 工具、赔付规范条款 RAG、温控/货损照片解析） |
| **P1 · 架构进阶** | **阶段 21**（规划/待办/技能包）<br>**阶段 24.1 + 24.4**（PG/Redis 存储 + OTel 观测 + 防注入护栏） | 将长任务稳定性与“单机 JSON → 共享数据库 + 标准可观测”打通，具备轻量团队上线条件。 | **推荐启用**（长流程进度可见、持久化与线上监控） |
| **P2 · 平台规模化** | **阶段 22**（A2A 远程多 Agent）<br>**阶段 23**（定时/Webhook 触发）<br>**阶段 24.2 / 24.3 / 24.5**（多 Worker 队列、多租户配额、灰度/Kill Switch/灾备） | 面向多实例高可用、多租户 SaaS、跨团队 Agent 协同与无人值守巡检的完整生产平台能力。 | **按需启用**（IoT 温控告警触发、多机高可用部署） |

### 三种推荐部署档位

| 档位 | 适用场景 | 启用的存储 / 锁 / 执行模式 |
| :--- | :--- | :--- |
| **单机版** | 本地开发、个人助手、离线回归与演示 | 本地 JSON + 内存锁 + 单进程 FastAPI（即 V2.0 基线 + 可选 MCP/本地向量库） |
| **轻量团队版** | 部门级/内部工具、并发适中（1～2 实例） | PostgreSQL（含 `pgvector`）+ 分布式锁 + MCP + OTel + 外部对象存储 |
| **多实例生产版** | 对外服务、多租户、长耗时与高可用场景 | PostgreSQL + Redis + 异步队列/多 Worker + Pub/Sub SSE + 容器沙箱 + 限流配额 + 灰度/Kill Switch |

---

## 六、可选依赖分层策略（`pyproject.toml` 规划）

延续现有 [pyproject.toml](../pyproject.toml) 的 `[project.optional-dependencies]` 机制（当前已有 `dev`、`tokens`），V2.5 新增扩展分组示例（具体版本在对应阶段启动时锁定）：

```toml
# 规划示意：核心 dependencies 保持轻量，按需 pip install -e ".[mcp,rag]"
[project.optional-dependencies]
dev = ["pytest>=8", "pytest-asyncio>=0.23", "httpx"]
tokens = ["tiktoken>=0.7"]
mcp = ["mcp"]                                  # 阶段 19：MCP 协议客户端
rag = ["numpy", "pgvector"]                    # 阶段 20：向量与混合检索（可按选型替换 qdrant-client / sqlite-vec）
multimodal = ["pypdf", "pillow"]               # 阶段 20：PDF / 图像预处理
scheduler = ["croniter"]                       # 阶段 23：Cron 表达式解析
postgres = ["psycopg[binary,pool]", "redis"]   # 阶段 24：共享存储、分布式锁与队列
otel = ["opentelemetry-api", "opentelemetry-sdk", "prometheus-client"]  # 阶段 24：观测导出
```

---

## 七、详细阶段规划（阶段 19–24，共 27 节）

> 与 V2.0 大纲一致：每行是一节课，较长模块按完整职责块拆分带写；独立阶段记录 `stage_19.md` ～ `stage_24.md` 在对应阶段**正式开始时**创建。

### 阶段 19：MCP 生态接入与工具沙箱增强

解决“工具只能写死在同进程 Python 函数里”的问题，安全接入外部 MCP 工具与资源，并为高危执行补齐隔离边界。

| 环节 | 主题 | 知识点与建议模块 | 复用 / 对接的 V2.0 插座 | 验收目标 | 状态 |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **19.1** | MCP 客户端与传输层 | 在 `agent/tools/mcp/client.py` 封装 `stdio` / `SSE` / `Streamable HTTP` 传输抽象、连接生命周期管理、健康检查与断连重连。 | `Config`、`Observability` Span | 连接本地 Mock MCP Server 可完成握手、列举、调用与优雅关闭；断连后返回结构化可重试错误而非挂死。 | 已规划 |
| **19.2** | 动态工具发现与命名空间注册 | 在 `agent/tools/mcp/adapter.py` 实现 `MCPToolAdapter`，将 `tools/list` Schema 转为 `ToolSpec`；`<server>.<tool>` 命名空间防冲突；未声明风险时默认保守 `RiskLevel`；记录 Schema 哈希检测远端漂移。 | `ToolRegistry`、`ToolSpec`、`ToolResult`、`ActionReceipt` | 两个 MCP Server 暴露同名工具不冲突；远端参数/输出异常按 `ToolErrorCategory` 归类；默认保守分级触发审批与回执。 | 已规划 |
| **19.3** | MCP 资源接入与安全沙箱 | 映射 MCP `resources` 为只读 `KnowledgeItem`；受控凭证注入（不进 LLM 上下文）；在 `agent/tools/sandbox.py` 提供出网 SSRF 拦截、目录白名单与子进程/容器隔离适配器。 | `KnowledgeSource`、`ToolPolicy`、`DataEgressPolicy` | MCP 资源带 `uri`/`version` 可溯源；工具越界访问内网地址或逃逸工作目录被拦截；凭证不出现在 Prompt/Trace/日志中。 | 已规划 |
| **19.4** | MCP 与沙箱联验 | 编写 `tests/test_mcp_and_sandbox.py`，以离线 Mock Server 贯通发现、双门禁授权、外发脱敏、审批恢复、写超时对账与断连降级。 | `ToolExecutor`、`Agent`、基线测试 | 模拟远端写超时后可结合回执对账防双写；全量回归基线继续通过。 | 已规划 |

> **关键边界**：严禁默认把所有外部 MCP 工具标为 `READ_ONLY`；对未声明幂等性的远端写工具，强制 `supports_idempotency=False` 并禁止自动重试。

---

### 阶段 20：混合检索（Hybrid RAG）与多模态解析

将纯内存 BM25 升级为可插拔的语义+字面混合检索，并基于 `ArtifactRef` 打通图片、PDF、表格等多模态输入与产物治理。

| 环节 | 主题 | 知识点与建议模块 | 复用 / 对接的 V2.0 插座 | 验收目标 | 状态 |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **20.1** | 文档解析与条款级切片管线 | 在 `agent/memory/ingestion.py` 实现文档导入器与结构化/条款级切片器（保留章节号、条款号与生效元数据），支持版本更新时 `revoke_source()` 批量撤回旧版。 | `KnowledgeItem`、`KnowledgeSource`、`AccessScope` | 规范文档按条款完整切分不截断“条件-结论”；新版本入库后旧版本自动撤回且不污染检索结果。 | 已规划 |
| **20.2** | Embedding 与混合检索存储 | 在 `agent/memory/vector_store.py` 定义 `EmbeddingProvider` 协议与 `HybridKnowledgeStore`：先执行元数据 + `AccessScope` 硬过滤，再做 BM25 + 向量双路召回、RRF 融合与可选 `Reranker`。 | `KnowledgeStore`、`select_knowledge()`、`DataEgressPolicy` | 同义改写问句能被语义召回；精确编号/术语由 BM25 保底；跨租户、过期、撤回策略行为与 16.3 100% 一致。 | 已规划 |
| **20.3** | L3 长期记忆语义升级 | 扩展 `agent/memory/long_term.py` 支持可选向量/混合召回、相似事实去重与冲突合并（保留更新时间与有效期）。 | `LongTermMemory`、`ContextSourceRef` | 语义相近的用户偏好可跨会话命中；重复或更新偏好时自动合并，避免上下文堆积冲突事实。 | 已规划 |
| **20.4** | 产物存储与多模态解析 | 在 `agent/artifacts.py` 定义 `ArtifactStore` 协议（本地沙箱 + 对象存储适配、SHA-256 校验与访问范围鉴权）；新增 OCR/PDF/表格前置解析器与 VLM 多模态消息封装；注册 `vision` 能力标签。 | `ArtifactRef`、`ModelProfile.extra_capabilities`、`DataEgressPolicy` | 对话历史只存 `ArtifactRef` 不存 Base64 原图；无权用户无法读取产物正文；不具备 `vision` 能力的模型在装配/调用前被拦截。 | 已规划 |
| **20.5** | 混合 RAG 与多模态联验 | 编写 `tests/test_rag_and_multimodal.py`（使用确定性离线 Fake Embedding 与模拟图文解析器）。 | `MemoryManager`、`Agent`、审计证据链 | 验证图文输入脱敏、条款级混合召回、废止版本 `EXCLUDE`/`ANNOTATE`/`FAIL` 三策略及 `[source_id@version]` 完整溯源。 | 已规划 |

> **关键边界**：Embedding 请求与多模态解析后的文本**同样属于数据外发/入上下文路径**，必须经过 `DataEgressPolicy`；向量召回阶段必须先按 `AccessScope` 过滤，绝不泄露跨租户失效条目。

---

### 阶段 21：规划、待办与技能包（Plan / Todo / Skill Pack）

补齐长步骤动态任务的稳定性（显式计划与重规划）以及领域能力的可复用打包与渐进式加载。

| 环节 | 主题 | 知识点与建议模块 | 复用 / 对接的 V2.0 插座 | 验收目标 | 状态 |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **21.1** | 显式计划与待办状态模型 | 在 `agent/planning.py` 定义 `Plan`、`TodoItem`（`pending`/`in_progress`/`blocked`/`done`/`skipped`/`failed`）与版本历史；持久化进 `RunRecord.checkpoint`，支持事件流推送进度更新。 | `RunRecord.checkpoint`、`AgentEvent`、`SuccessCriteria` | 进程重启后计划与已完成项完整恢复；未关联成功工具/证据的 Todo 不可被模型口头标记为 `done`（可配置强校验）。 | 已规划 |
| **21.2** | Plan-and-Execute 与动态重规划 | 实现 `PlannerStep` / `PlanExecutor`：轻量任务直通不强行规划；步骤失败或新证据到达时支持 `replan()` 并记录 diff；设置 `max_replans` 上限防死循环。 | 16.5 `Step`、`RunBudget`、`CancellationToken` | 简单问答不增加额外规划 LLM 调用；复杂任务遇阻可生成 v2 计划继续推进；超重规划次数或预算时明确终止。 | 已规划 |
| **21.3** | 技能包（Skill Pack）与渐进加载 | 在 `agent/skills.py` 定义不可变 `SkillPack`（版本号、摘要、详细指令、工具子集、可选 Workflow、`SuccessCriteria` 与样例）及 `SkillCatalog`；实现“先看目录摘要 → 命中后再加载指令与工具 Schema”两阶段注入。 | `AgentSpec`、`ToolPolicy`、`compute_config_hash()` | 挂载 20+ 技能时初始上下文仅含简短摘要；激活目标技能后才暴露对应工具与指令；运行记录可追溯所用技能版本。 | 已规划 |
| **21.4** | 长任务规划与技能包联验 | 编写 `tests/test_planning_and_skills.py`，离线脚本驱动多步长任务、中途失败重规划、审批挂起续跑与多技能切换。 | `RunWaitManager`、阶段 17 证据审计 | 挂起恢复后跳过已完成 Todo 不重复写入；审计记录包含计划版本演进与激活的技能包清单。 | 已规划 |

---

### 阶段 22：A2A 远程代理与多 Agent 协作

在 16.5 单进程 Workflow 之上，扩展跨服务 Agent 发现、异步委托与常用多 Agent 协作模式。

| 环节 | 主题 | 知识点与建议模块 | 复用 / 对接的 V2.0 插座 | 验收目标 | 状态 |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **22.1** | AgentCard 与 A2A 协议适配 | 在 `agent/collab/a2a.py` 定义 `AgentCard`（身份、版本、输入输出 Schema、能力与端点）及 `RemoteAgentClient` / `RemoteAgentStep`；支持跨服务 `trace_id`/`parent_span_id` 透传。 | `AgentSpec`、16.5 `Step`、`Tracer`、`DataEgressPolicy` | 本地 Workflow 可像调用普通步骤一样调用远端 Agent；外发报文按 `DataEgressPolicy` 过滤；Trace 可串联父子服务调用。 | 已规划 |
| **22.2** | 远程长任务异步挂起与回调 | 远端耗时委托支持异步模式：提交任务后将父运行挂起为 `WaitKind.EXTERNAL_SIGNAL`；远端回调（验签）或轮询命中后唤醒父运行；支持父取消向远端传播。 | `RunWaitManager`、`WaitRecord`、18.2 `/v1/runs/{run_id}/resume` | 父进程重启后收到远端回调仍能准确恢复同一 `run_id`；非法签名或错误 `wait_id` 被拒绝；取消父任务同步通知远端取消。 | 已规划 |
| **22.3** | 通用多 Agent 协作模板 | 在 `agent/collab/patterns.py` 基于 Workflow 封装 3 种标准模板：`Router`（路由分发）、`Supervisor/Worker`（拆解汇总）、`Maker-Checker`（生成-独立复核，带最大修订轮次）。 | 16.5 `Step`、`AgentCatalog`、17.1 `SuccessCriteria` | 同一 `Maker-Checker` 模板可复用任意两个 `AgentSpec`；复核驳回后触发修订，超上限输出 `PARTIAL`/`FAILED`。 | 已规划 |
| **22.4** | 协作防失控与联验 | 强制传递剩余委托深度 `max_depth`、共享/切分 `RunBudget` 与**权限只缩不扩**规则；编写 `tests/test_multi_agent_a2a.py` 做双服务离线仿真联验。 | `ToolContext`、`CompositeToolPolicy`、`RunBudget` | A→B→A 循环委托被 `max_depth` 拦截；低权限用户无法借高权限子 Agent 越权写盘；总预算超限及时中止全部子任务。 | 已规划 |

---

### 阶段 23：定时触发、事件驱动与无人值守闭环

让框架从“人问才答”升级为“按计划或外部事件主动发起任务、遇高危自动外推审批、失败可控兜底”。

| 环节 | 主题 | 知识点与建议模块 | 复用 / 对接的 V2.0 插座 | 验收目标 | 状态 |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **23.1** | `TriggerSpec` 与定时调度器 | 在 `agent/triggers/scheduler.py` 定义 `TriggerSpec`（Cron / Interval / One-shot）、并发策略（`skip` / `queue` / `cancel_previous`）与防漂移调度；绑定显式最小权限服务账号 `ToolContext(invocation_source="schedule")`。 | `TaskRequest`、18.1 `AgentRuntime`、`ToolContext` | 到点自动提交标准 `TaskRequest`；上次未结束时按配置执行跳过/排队/取消旧运行；服务账号越权调用被双门禁拦截。 | 已规划 |
| **23.2** | Webhook 事件接入与防风暴 | 在 `agent/triggers/webhook.py` 实现验签（HMAC/Token）、事件→`TaskRequest` 映射、唤醒等待中 `EXTERNAL_SIGNAL` 运行，以及 `idempotency_key` + 冷却窗口去重。 | `app/main.py`、`WaitKind.EXTERNAL_SIGNAL` | 同一告警 1 分钟内连发 10 次仅合并触发 1 次有效运行；伪造签名返回 `401/403`；回调事件可精准唤醒对应运行。 | 已规划 |
| **23.3** | 无人值守审批通知与死信治理 | 在 `agent/triggers/notifier.py` 定义 `NotificationChannel` 协议（适配企微/钉钉/飞书/邮件/Webhook）；挂起审批时自动外发脱敏摘要与恢复链接；连续失败入死信存储（DLQ）供人工重放；强制要求 `RunBudget` 与 `deadline_at`。 | `DataEgressPolicy`、`RunBudget`、14.4 `deadline_at` | 未配置预算或超时的无人值守触发器拒绝注册；高危挂起触发通知且不含敏感原文；失败任务进 DLQ 可查可重试。 | 已规划 |
| **23.4** | 触发与事件闭环联验 | 编写 `tests/test_triggers.py`（使用可控假时钟与 Mock 通知通道），离线覆盖定时巡检、告警风暴去重、挂起通知+外部批准恢复与死信重放。 | 全量回归基线 | 所有触发路径不依赖真实系统 sleep，确定性快速通过。 | 已规划 |

---

### 阶段 24：共享服务部署、安全治理与上线验收

将单机实现替换为多实例生产基建，补齐上线前必须具备的安全防线、观测告警、发布回滚与灾备能力。

| 环节 | 主题 | 知识点与建议模块 | 复用 / 对接的 V2.0 插座 | 验收目标 | 状态 |
| :---: | :--- | :--- | :--- | :--- | :---: |
| **24.1** | 共享持久化存储 | 在 `agent/storage/postgres.py`（及迁移脚本 `migrations/`）实现 `PostgresSessionStore`、`PostgresRunStore`、`PostgresActionReceiptStore`、评测与审计存储；`version` 乐观锁 + `action_key` 唯一索引 + Redis 可选热缓存。 | `SessionStore`、`RunStore`、`ActionReceiptStore`、阶段 17 存储协议 | 双实例交替读写同一 `session_id`/`run_id` 无丢更新；并发重复 `claim(action_key)` 由数据库唯一约束保证仅一方成功；提供契约测试套件对内存/JSON/PG 跑同一组断言。 | 已规划 |
| **24.2** | 分布式租约锁与多 Worker 队列 | 在 `agent/runtime/distributed.py` 实现带 TTL、心跳续租与 fencing token 的 `DistributedRunLock`；引入任务队列（Redis Streams / ARQ 等），API 网关只做鉴权入队与 Redis Pub/Sub SSE 转发，后台无状态 Worker 池消费执行。 | `RunController`、`AgentEvent`、`app/main.py` | 两台 Worker 同时收到同一 `run_id` 恢复请求仅一台获锁；强杀执行中的 Worker 后，租约过期由另一台 Worker 从最近 `checkpoint` 接管且不双写。 | 已规划 |
| **24.3** | 多租户隔离、限流与成本配额 | 在 `agent/governance/quota.py` 实现按 `tenant_id` 的并发隔离、令牌桶限流、日/月 Token 与费用配额硬熔断，并复核存储/知识/产物查询全部强制带 `tenant_id` 条件。 | `AccessScope`、`ToolContext.tenant_id`、`RunBudget`、16.4 Hook | 租户 A 无法通过猜测 ID 读取租户 B 的运行、知识或产物；超限流返回 `429`；超日/月配额立即阻断并落明确错误码。 | 已规划 |
| **24.4** | 生产可观测性与安全护栏 | 新增 `OtelTraceExporter` 与 Prometheus 指标（QPS、TTFT、P95、错误率、审批挂起时长、Token/费用）；新增 Prompt Injection / 工具输出投毒检测 Hook（`fail_closed` / 标记隔离）；规范密钥托管与日志脱敏复核。 | `TraceExporter`、16.4 Hook、`DataEgressPolicy` | 可导出标准 OTel Span 与 `/metrics`；工具返回中嵌入恶意指令尝试越权调用高危工具时被拦截或隔离；全链路日志扫描无明文密钥/敏感字段。 | 已规划 |
| **24.5** | 发布治理、应急开关与灾备 | 基于 `AgentSpec` + `config_hash` 实现灰度路由（Canary）与一键回滚；新增动态 `KillSwitch`（无需发版禁掉指定工具/Agent/全局切备模）；编写数据库备份、审计归档与恢复演练脚本。 | `AgentCatalog`、`ToolPolicy`、16.4 Hook | 灰度切换时挂起中的老运行保持出生版本可审计；打开 Kill Switch 后新调用毫秒级拦截；备份文件可恢复到空库并通过只读核验。 | 已规划 |
| **24.6** | V2.5 生产就绪综合验收 | 执行离线/容器化集成测试、并发压测与混沌故障注入（杀 Worker、LLM 限流、MCP 断连、DB 抖动）；逐项核对下节验收矩阵与上线门禁；更新文档并归档 `codex/v2.5`。 | 全部基线测试与离线回放 | 全部验收证据归档，确认单机/团队/生产三档部署均按文档可启动，`main` 保持稳定并支撑 V3 业务接入。 | 已规划 |

---

## 八、V2.5 生产级综合验收矩阵

延续 V2.0 的六类通用验收矩阵，V2.5 验收必须额外观察到以下 6 项生产证据：

| 验收形态 | 必须观察到的结果 |
| :--- | :--- |
| **外部 MCP 写工具与断连** | 工具经命名空间动态注册，默认保守分级；受双门禁与外发脱敏管制；远端超时或断连后可经回执对账，保持一次可见写入。 |
| **条款级混合 RAG + 多模态** | 图文单据以 `ArtifactRef` 流转（无 Base64 入历史）；同义问句可命中；废止/过期/跨租户条目严格按策略处理；回答可追溯至 `[source_id@version]`。 |
| **长任务规划与技能按需加载** | 10+ 步任务持久化 `Plan`/`TodoItem`；遇错触发受限重规划；审批挂起跨重启续跑跳过已完成项；未激活技能的工具不进入上下文。 |
| **跨服务 A2A 协作与防失控** | 远端长任务经 `EXTERNAL_SIGNAL` 异步唤醒；`trace_id` 跨服务贯通；循环委托被 `max_depth` 拦停；权限不放大、共享预算有效。 |
| **无人值守触发与审批外推** | 定时与 Webhook 均带最小权限服务账号与强制预算；告警风暴按冷却窗口合并；高危挂起发出脱敏通知，外部批准后完成闭环。 |
| **多实例容灾与应急治理** | 双网关 + 双 Worker 下强杀执行节点不丢状态不双写；租户间零越权；超配额限流生效；Kill Switch 动态禁工具无需发版；OTel/指标完整。 |

---

## 九、真实上线前就绪门禁（Production Readiness Checklist）

> **关于“做完 V2.5 是否即可上线”的客观边界**：完成 V2.0 + V2.5 后，框架的**内核机制、外部对接与分布式底座**已完整覆盖企业级 Agent 的工程需求；但任何系统真正面向生产流量上线前，仍需逐项勾选以下运行期与安全门禁（代码完备 ≠ 自动具备运维与合规就绪）：

- [ ] **密钥与凭证治理**：API Key、数据库密码、MCP/Webhook 凭证全部交由环境变量分层或 KMS/Vault 托管，支持无停机轮换；绝不写入 `AgentSpec`、`RunRecord`、`ActionReceipt` 或 Git 仓库。
- [ ] **内容安全与防注入**：用户输入、知识库文档与第三方 MCP 工具返回均视为**不可信输入**；已启用外发脱敏、越权拦截、Prompt Injection 检测及必要的输出合规审查。
- [ ] **工具执行隔离**：涉及文件写入、脚本执行、外部 HTTP 请求的工具已施加目录白名单、SSRF 内网禁访、CPU/内存/超时硬限及最小权限隔离。
- [ ] **成本与滥用兜底**：同时具备单次 `RunBudget` + 租户日/月 Token/费用配额 + 接口速率限制 + 异常循环/高频失败告警，防止 Bug 或恶意流量击穿账单。
- [ ] **SLO、告警与值守预案**：明确可用性、TTFT、P95、错误率与审批积压阈值；配置日志集中检索与告警通知；准备 Kill Switch、模型降级切换、版本回滚的 Runbook。
- [ ] **压测与故障演练**：在预发环境实际演练过并发峰值、LLM 上游 429/5xx、Worker 强杀重启、MCP 不可用、数据库备份恢复，确认 RTO/RPO 符合业务预期。
- [ ] **数据留存与合规**：明确会话、产物、Trace、审计包与回执的保留周期（TTL）、脱敏口径以及用户数据撤回/删除的级联处理流程。

---

## 十、教学与提交约定（沿用 V2.0）

- **启动时机**：待 V2.0 阶段 18.5 验收并归档 `codex/v2.0` 后，按需选择 **P0 → P1 → P2** 顺序进入，不必强行串行等待所有 P2 完成才启动 V3 业务验证。
- **阶段记录**：每个阶段开始时创建 `study_records/stage_<N>.md`（沿用 [stage_16.md](stage_16.md) 的架构图、环节进度、模块设计、预期验收与实际记录格式）。
- **带写与验收**：沿用 [学习索引](README.md#教练式带写流程) 的教练式带写方式，每节代码先离线验收再跑全量 `pytest` 与离线回放；学习时长登记至 [time_log.md](time_log.md)。
- **提交规范**：沿用 `study(stage-19.1): MCP 客户端与传输层` 格式，每次只提交本节相关文件；所有指标、测试数与提交号均以实际运行证据为准。
