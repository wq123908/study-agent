"""组装工厂：根据 Config 一站式构建 Agent（CLI / API / 评测共用）。"""
from __future__ import annotations
from collections.abc import Iterable
from dataclasses import replace

from agent.agent_spec import AgentSpec, CompositeToolPolicy
from agent.config import Config
from agent.data_policy import DataEgressPolicy, DataPurpose
from agent.engine.core import Agent
from agent.execution_policy import RetryPolicy, RunBudget
from agent.hooks import (
    BaseExtension,
    ExtensionHook,
    HookManager,
)
from agent.llm.provider import AsyncLLM, LLMClient, PolicyEnforcingLLM
from agent.run_store import JsonFileRunStore, RunStore
from agent.memory import (
    ContextWindowBuilder,
    JsonFileSessionStore,
    KnowledgePolicy,
    KnowledgeStore,
    LongTermMemory,
    MemoryManager,
    SessionStore,
    Summarizer,
)
from agent.observability.tracer import (
    JsonlTraceExporter,
    TraceExporter,
    Tracer,
)
from agent.tools import (
    ActionReceiptStore,
    JsonFileActionReceiptStore,
    ToolExecutor,
    ToolRegistry,
    default_registry,
)
from agent.tools.executor import FaultInjector
from agent.tools.policy import ToolPolicy

from agent.llm.capabilities import (
    CapabilityRequirements,
    ModelCapabilityRegistry,
    default_capability_registry,
)

DEFAULT_SYSTEM_PROMPT = (
    "你是小助手，一个由 DeepSeek 模型驱动的中文 AI 助手。"
    "如果有人问你的身份或底层模型，如实说明你是基于 DeepSeek 的助手，不要声称自己是其他公司的模型。"
    "回答简洁，一般不超过三句话。"
    "涉及时间、日期或数学计算时，必须调用工具获取准确结果，不要猜测。"
    "用户明确要求你记住某件事时，调用 remember_fact 工具。"
    "工具返回错误时，根据错误提示修正参数后重试；不要编造工具没有返回的信息。"
)

def build_agent(
    config: Config,
    *,
    llm: LLMClient | None = None,
    registry: ToolRegistry | None = None,
    store: SessionStore | None = None,
    long_term: LongTermMemory | None = None,
    exporters: list[TraceExporter] | None = None,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    background_summary: bool = True,
    fault_injector: FaultInjector | None = None,
    run_store: RunStore | None = None,
    policy: ToolPolicy | None = None,
    data_policy: DataEgressPolicy | None = None,
    llm_purpose: DataPurpose = DataPurpose.GENERATION,
    retry_policy: RetryPolicy | None = None,
    default_budget: RunBudget | None = None,
    receipt_store: ActionReceiptStore | None = None,
    name: str = "小助手",
    agent_id: str | None = None,
    agent_version: str | None = None,
    config_hash: str | None = None,
    capability_registry: ModelCapabilityRegistry | None = None,
    allow_unknown_model: bool = True,
    knowledge_store: KnowledgeStore | None = None,
    knowledge_policy: KnowledgePolicy | None = None,
    hooks: HookManager | Iterable[ExtensionHook | BaseExtension] | None = None,
) -> Agent:
    """按配置组装完整 Agent；所有外部依赖与安全/执行/回执策略均支持统一注入。"""
    if llm is None:
        llm = AsyncLLM(
            config,
            data_policy=data_policy,
            purpose=llm_purpose,
            capability_registry=capability_registry,
            allow_unknown_model=allow_unknown_model,
        )
    elif data_policy is not None and not isinstance(
        llm,
        (AsyncLLM, PolicyEnforcingLLM),
    ):
        prefix = "eval" if llm_purpose is DataPurpose.EVALUATION else "llm"
        llm = PolicyEnforcingLLM(
            llm,
            data_policy=data_policy,
            recipient=f"{prefix}:{config.model}",
            purpose=llm_purpose,
        )
    memory = MemoryManager(
        store=store or JsonFileSessionStore(config.sessions_dir),
        window=ContextWindowBuilder(max_tokens=config.context_max_tokens),
        summarizer=Summarizer(llm),
        long_term=(
            long_term
            if long_term is not None
            else LongTermMemory(config.long_term_path)
        ),
        summary_trigger_tokens=config.summary_trigger_tokens,
        long_term_top_k=config.long_term_top_k,
        background_summary=background_summary,
        knowledge_store=knowledge_store,
        knowledge_policy=knowledge_policy,
    )
    executor = ToolExecutor(
        registry or default_registry(),
        default_timeout=config.tool_timeout,
        max_concurrency=config.tool_max_concurrency,
        max_output_chars=config.tool_max_output_chars,
        fault_injector=fault_injector,
        policy=policy,
        data_policy=data_policy,
        retry_policy=retry_policy,
        receipt_store=(
            receipt_store
            if receipt_store is not None
            else JsonFileActionReceiptStore(config.receipts_dir)
        ),
    )
    tracer = Tracer(
        exporters
        if exporters is not None
        else [JsonlTraceExporter(config.traces_dir)]
    )
    return Agent(
        llm=llm,
        memory=memory,
        executor=executor,
        system_prompt=system_prompt,
        name=name,
        max_steps=config.max_steps,
        max_input_chars=config.max_input_chars,
        tracer=tracer,
        workspace_dir=config.workspace_dir,
        run_store=run_store or JsonFileRunStore(config.runs_dir),
        default_budget=default_budget,
        agent_id=agent_id,
        agent_version=agent_version,
        config_hash=config_hash,
        hooks=hooks,
    )

def build_agent_from_spec(
    config: Config,
    spec: AgentSpec,
    *,
    llm: LLMClient | None = None,
    registry: ToolRegistry | None = None,
    store: SessionStore | None = None,
    long_term: LongTermMemory | None = None,
    exporters: list[TraceExporter] | None = None,
    background_summary: bool = True,
    fault_injector: FaultInjector | None = None,
    run_store: RunStore | None = None,
    policy: ToolPolicy | None = None,
    data_policy: DataEgressPolicy | None = None,
    llm_purpose: DataPurpose = DataPurpose.GENERATION,
    retry_policy: RetryPolicy | None = None,
    default_budget: RunBudget | None = None,
    receipt_store: ActionReceiptStore | None = None,
    capability_registry: ModelCapabilityRegistry | None = None,
    validate_capabilities: bool | None = None,
    allow_unknown_model: bool = False,
    knowledge_store: KnowledgeStore | None = None,
    knowledge_policy: KnowledgePolicy | None = None,
    hooks: HookManager | Iterable[ExtensionHook | BaseExtension] | None = None,
) -> Agent:
    """按 AgentSpec 装配运行实例：不修改原 config，工具策略按 AND 交集叠加。"""
    effective_config = replace(
        config,
        model=spec.model if spec.model is not None else config.model,
        fallback_model=(
            spec.fallback_model
            if spec.fallback_model is not None
            else config.fallback_model
        ),
        temperature=(
            spec.temperature
            if spec.temperature is not None
            else config.temperature
        ),
        max_steps=(
            spec.max_steps
            if spec.max_steps is not None
            else config.max_steps
        ),
        max_input_chars=(
            spec.max_input_chars
            if spec.max_input_chars is not None
            else config.max_input_chars
        ),
        tool_timeout=(
            spec.tool_timeout
            if spec.tool_timeout is not None
            else config.tool_timeout
        ),
    ).validate()

    tool_registry = registry or default_registry()
    should_validate = (
        validate_capabilities
        if validate_capabilities is not None
        else capability_registry is not None
    )
    active_cap_registry = capability_registry
    if should_validate:
        active_cap_registry = capability_registry or default_capability_registry()
        if spec.allowed_tools is not None:
            has_tools = bool(spec.allowed_tools - spec.denied_tools)
        else:
            has_tools = bool(set(tool_registry.names()) - spec.denied_tools)
        reqs = CapabilityRequirements.from_agent_spec(
            spec,
            min_context_tokens=effective_config.context_max_tokens,
            has_tools=has_tools,
            require_streaming=True,
        )
        active_cap_registry.validate_pair(
            effective_config.model,
            reqs,
            fallback_model=effective_config.fallback_model or None,
            allow_unknown=allow_unknown_model,
        )

    merged_policy = CompositeToolPolicy.merge(
        spec.to_tool_policy(),
        policy,
    )
    effective_retry = (
        retry_policy if retry_policy is not None else spec.retry_policy
    )
    effective_budget = (
        default_budget if default_budget is not None else spec.default_budget
    )
    return build_agent(
        effective_config,
        llm=llm,
        registry=tool_registry,
        store=store,
        long_term=long_term,
        exporters=exporters,
        system_prompt=spec.system_prompt,
        name=spec.name,
        background_summary=background_summary,
        fault_injector=fault_injector,
        run_store=run_store,
        policy=merged_policy,
        data_policy=data_policy,
        llm_purpose=llm_purpose,
        retry_policy=effective_retry,
        default_budget=effective_budget,
        receipt_store=receipt_store,
        agent_id=spec.agent_id,
        agent_version=spec.version,
        config_hash=spec.config_hash,
        capability_registry=active_cap_registry,
        allow_unknown_model=allow_unknown_model,
        knowledge_store=knowledge_store,
        knowledge_policy=knowledge_policy,
        hooks=hooks,
    )