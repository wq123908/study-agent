"""异步 Agent 引擎：流式 ReAct 循环 + 事务性记忆提交 + 并发工具调度 + 死循环护栏 + 人工审批（HITL）。"""
from __future__ import annotations

import copy
import logging
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any, AsyncIterator

from agent.engine.events import (
    APPROVAL_REQUIRED,
    APPROVAL_RESOLVED,
    CONTENT_DELTA,
    DONE,
    RUN_START,
    STEP_START,
    THINKING_DELTA,
    TOOL_CALL_RESULT,
    TOOL_CALL_START,
    AgentEvent,
    error_event,
) 
from agent.data_policy import DataPolicyViolationError
from agent.execution_policy import (
    BudgetExceededError,
    BudgetTracker,
    LoopTrippedError,
    RunBudget,
)
from agent.engine.guardrails import LoopGuard, validate_user_input
from agent.llm.provider import LLMClient, LLMError
from agent.hooks import (
    BaseExtension,
    ExtensionHook,
    HookBlockedError,
    HookEmitResult,
    HookError,
    HookExecutionError,
    HookManager,
    HookStage,
    coerce_hook_manager,
)
from agent.memory.knowledge import AccessScope
from agent.memory.manager import MemoryManager
from agent.memory.store import InvalidSessionId
from agent.message import ASSISTANT, TOOL, USER, Message, ToolCallItem
from agent.observability.tracer import (
    Trace,
    Tracer,
    activate_trace,
    current_trace,
    deactivate_trace,
    span,
)
from agent.state import PendingApproval, RunStatus, SessionState
from agent.tools.base import ToolContext
from agent.tools.executor import ToolExecutor
from agent.result import TaskError, TaskOutcome, TaskResult
from agent.run_control import (
    CancellationToken,
    RunAlreadyActiveError,
    RunCancelledError,
    RunController,
    RunDeadlineExceededError,
)
from agent.run_lifecycle import RunLifecycle
from agent.run_state import RunPhase, RunRecord
from agent.run_store import InMemoryRunStore, RunStore
from agent.run_wait import (
    ResumeInput,
    RunWaitManager,
    WaitKind,
    WaitMismatchError,
    WaitRecord,
    get_pending_wait,
)

logger = logging.getLogger(__name__)

DUPLICATE_CALL_NOTICE = (
    "[护栏] 你已经用完全相同的参数调用过该工具，结果见上文。"
    "请直接基于已有结果回答，或更换思路。"
)
REJECTED_NOTICE = (
    "[已拒绝] 用户拒绝执行该操作。请告知用户该操作未执行，并询问是否需要其他帮助。"
)
FINALIZE_NOTICE = (
    "[系统提示] 已达到工具调用上限，请停止调用工具，直接基于已有信息给出最终回答。"
)


class Agent:
    def __init__(
        self,
        *,
        llm: LLMClient,
        memory: MemoryManager,
        executor: ToolExecutor,
        system_prompt: str,
        name: str = "小助手",
        max_steps: int = 8,
        max_input_chars: int = 8000,
        tracer: Tracer | None = None,
        workspace_dir: str | Path | None = None,
        run_store: RunStore | None = None,
        default_budget: RunBudget | None = None,
        agent_id: str | None = None,
        agent_version: str | None = None,
        config_hash: str | None = None,
        hooks: HookManager | Iterable[ExtensionHook | BaseExtension] | None = None,
    ) -> None:
        self.llm = llm
        self.memory = memory
        self.executor = executor
        self.system_prompt = system_prompt
        self.name = name
        self.max_steps = max_steps
        self.max_input_chars = max_input_chars
        self.tracer = tracer or Tracer()
        self.workspace_dir = Path(workspace_dir) if workspace_dir else None
        self.default_budget: RunBudget = default_budget or RunBudget()
        self._running: set[str] = set()     # 单进程会话互斥集合（多实例可换分布式锁）
        self.run_store: RunStore = run_store or InMemoryRunStore()
        self.run_lifecycle = RunLifecycle(self.run_store)
        self.run_wait = RunWaitManager(self.run_lifecycle)
        self.run_controller = RunController(
            self.run_lifecycle,
            wait_manager=self.run_wait,
        )
        self.agent_id = agent_id
        self.agent_version = agent_version
        self.config_hash = config_hash
        self._run_sources: dict[str, list[dict[str, Any]]] = {}
        self.hooks: HookManager = coerce_hook_manager(hooks)
        self._run_hook_errors: dict[str, list[dict[str, Any]]] = {}

    # ================================================================== 底层原子零件
    async def _call_llm(
        self,
        state: SessionState,
        working: list[Message],
        query: str,
        tools: list[dict[str, Any]] | None,
        extra_notice: str | None = None,
        *,
        token: CancellationToken | None = None,
        tracker: BudgetTracker | None = None,
        run_id: str | None = None,
        access_scope: AccessScope | None = None,
    ) -> AsyncIterator[AgentEvent | Message]:
        if token is not None:
            token.check()
        if tracker is not None:
            tracker.consume_llm_call()
        bundle = self.memory.build_context(
            state,
            working,
            self.system_prompt,
            query,
            access_scope=access_scope,
        )
        self._record_context_sources(
            run_id,
            bundle.sources,
        )
        messages = bundle.messages
        if extra_notice:
            messages = messages + [
                {
                    "role": USER,
                    "content": extra_notice,
                }
            ]
        before_model = await self._emit_hook(
            HookStage.BEFORE_MODEL,
            payload={
                "query": query,
                "messages": messages,
                "tools": tools,
                "sources": [s.to_record() for s in bundle.sources],
            },
            run_id=run_id,
            session_id=state.session_id,
            user_id=state.user_id,
        )
        messages = before_model.payload["messages"]
        tools = before_model.payload["tools"]
        completed: Message | None = None
        async for ev in self.llm.stream_chat(
            messages,
            tools,
        ):
            if token is not None:
                token.check()
            if ev.type == "content_delta":
                yield AgentEvent(
                    type=CONTENT_DELTA,
                    data={"delta": ev.delta},
                )
            elif ev.type == "reasoning_delta":
                yield AgentEvent(
                    type=THINKING_DELTA,
                    data={"delta": ev.delta},
                )
            elif ev.type == "message_complete":
                completed = ev.message
                if (tr := current_trace()) is not None and ev.usage:
                    tr.add_usage(ev.usage)
                if tracker is not None and ev.usage:
                    tracker.add_usage(ev.usage)
        if completed is None:
            raise LLMError("模型未返回完整消息")
        await self._emit_hook(
            HookStage.AFTER_MODEL,
            payload={
                "query": query,
                "message": completed,
                "content": completed.content,
                "tool_calls": [tc.name for tc in completed.tool_calls],
            },
            run_id=run_id,
            session_id=state.session_id,
            user_id=state.user_id,
        )
        yield completed

    def _build_tool_context(
        self,
        state: SessionState,
        *,
        run_id: str | None = None,
        base_ctx: ToolContext | None = None,
        invocation_source: str = "direct",
    ) -> ToolContext:
        """统一组装工具执行上下文：直接调用与审批恢复共用同一身份、角色与权限。"""
        if base_ctx is None:
            return ToolContext(
                session_id=state.session_id,
                user_id=state.user_id,
                workspace_dir=self.workspace_dir,
                long_term=self.memory.long_term,
                run_id=run_id,
                invocation_source=invocation_source,
            )
        return ToolContext(
            session_id=state.session_id,
            user_id=(
                base_ctx.user_id
                if base_ctx.user_id != "default"
                else state.user_id
            ),
            workspace_dir=base_ctx.workspace_dir or self.workspace_dir,
            long_term=base_ctx.long_term or self.memory.long_term,
            extras=dict(base_ctx.extras),
            run_id=run_id or base_ctx.run_id,
            tenant_id=base_ctx.tenant_id,
            roles=base_ctx.roles,
            permissions=base_ctx.permissions,
            invocation_source=invocation_source,
        )

    async def _execute_calls(
        self,
        calls: list[ToolCallItem],
        working: list[Message],
        state: SessionState,
        *,
        blocked: set[str],
        rejected: set[str] | None = None,
        run_id: str | None = None,
        tool_ctx: ToolContext | None = None,
        invocation_source: str = "direct",
        token: CancellationToken | None = None,
        tracker: BudgetTracker | None = None,
    ) -> AsyncIterator[AgentEvent]:
        rejected = rejected or set()
        raw_runnable = [
            c
            for c in calls
            if c.id not in blocked and c.id not in rejected
        ]
        if token is not None:
            token.check()

        effective_map: dict[str, ToolCallItem] = {}
        runnable: list[ToolCallItem] = []
        for c in raw_runnable:
            before_tool = await self._emit_hook(
                HookStage.BEFORE_TOOL,
                payload={
                    "tool_call_id": c.id,
                    "name": c.name,
                    "arguments": c.arguments,
                    "invocation_source": invocation_source,
                },
                run_id=run_id,
                session_id=state.session_id,
                user_id=state.user_id,
            )
            updated_args = before_tool.payload["arguments"]
            if not isinstance(updated_args, str):
                raise ValueError(
                    f"BEFORE_TOOL Hook 改写的 arguments 必须是 JSON 字符串，"
                    f"实际为 {type(updated_args).__name__}"
                )
            eff = (
                ToolCallItem(
                    id=c.id,
                    name=c.name,
                    arguments=updated_args,
                )
                if updated_args != c.arguments
                else c
            )
            effective_map[c.id] = eff
            runnable.append(eff)

        if tracker is not None and runnable:
            tracker.consume_tool_call(len(runnable))
        for c in calls:
            eff = effective_map.get(c.id, c)
            status = (
                "blocked"
                if c.id in blocked
                else "rejected"
                if c.id in rejected
                else "running"
            )
            yield AgentEvent(
                type=TOOL_CALL_START,
                data={
                    "tool_call_id": eff.id,
                    "name": eff.name,
                    "arguments": eff.arguments,
                    "status": status,
                },
            )

        ctx = self._build_tool_context(
            state,
            run_id=run_id,
            base_ctx=tool_ctx,
            invocation_source=invocation_source,
        )
        batch = await self.executor.execute_batch(
            runnable,
            ctx,
            token=token,
        )
        results = {r.tool_call_id: r for r in batch}

        for c in calls:
            eff = effective_map.get(c.id, c)
            if c.id in blocked:
                content = DUPLICATE_CALL_NOTICE
                ok = False
                error_type: str | None = "duplicate_call"
                duration = 0.0
                skipped_reason: str | None = "duplicate_call"
            elif c.id in rejected:
                content = REJECTED_NOTICE
                ok = False
                error_type = "rejected"
                duration = 0.0
                skipped_reason = "rejected"
            else:
                r = results[c.id]
                content = r.content
                ok = r.ok
                error_type = r.error_type
                duration = r.duration_ms
                skipped_reason = None
            after_tool = await self._emit_hook(
                HookStage.AFTER_TOOL,
                payload={
                    "tool_call_id": eff.id,
                    "name": eff.name,
                    "arguments": eff.arguments,
                    "ok": ok,
                    "error_type": error_type,
                    "content": content,
                    "duration_ms": duration,
                    "invocation_source": invocation_source,
                    "skipped_reason": skipped_reason,
                },
                run_id=run_id,
                session_id=state.session_id,
                user_id=state.user_id,
            )
            content = str(after_tool.payload["content"])
            working.append(
                Message(
                    role=TOOL,
                    tool_call_id=eff.id,
                    name=eff.name,
                    content=content,
                    metadata={
                        "ok": ok,
                        "error_type": error_type,
                        "duration_ms": duration,
                    },
                )
            )
            yield AgentEvent(
                type=TOOL_CALL_RESULT,
                data={
                    "tool_call_id": eff.id,
                    "name": eff.name,
                    "ok": ok,
                    "error_type": error_type,
                    "duration_ms": duration,
                    "output_preview": content[:200],
                },
            )

    # ================================================================== 辅助
    async def _commit_idle(
        self,
        state: SessionState,
        working: list[Message],
    ) -> None:
        state.messages = list(working)
        state.status = RunStatus.IDLE
        state.pending = None
        await self.memory.commit(state)

    def _pending_tools_payload(self, state: SessionState) -> list[dict[str, Any]]:
        if not state.pending or not state.messages:
            return []
        last = state.messages[-1]
        wanted = set(state.pending.tool_call_ids)
        return [
            {
                "tool_call_id": tc.id,
                "name": tc.name,
                "arguments": tc.arguments,
                "risk_level": getattr(
                    self.executor.risk_of(tc.name),
                    "value",
                    "UNKNOWN",
                ),
            }
            for tc in last.tool_calls
            if tc.id in wanted
        ]
     
    # ================================================================== 公共 API
    async def chat_stream(
        self,
        session_id: str,
        user_input: str,
        user_id: str = "default",
        *,
        deadline_at: float | None = None,
        tool_ctx: ToolContext | None = None,
        budget: RunBudget | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """处理一条用户输入，以事件流形式返回整个推理过程。"""
        text = (user_input or "").strip()
        if (
            problem := validate_user_input(
                text,
                self.max_input_chars,
            )
        ) is not None:
            yield error_event(
                "invalid_input",
                problem,
            )
            return

        async for event in self._guarded_run(
            name="agent.chat",
            session_id=session_id,
            user_id=user_id,
            trace_input=text,
            create_run=True,
            deadline_at=deadline_at,
            body_fn=lambda rid, tok: self._chat_body(
                session_id,
                user_id,
                text,
                run_id=rid,
                token=tok,
                tool_ctx=tool_ctx,
                budget=budget,
            ),
        ):
            yield event

    async def chat(
        self,
        session_id: str,
        user_input: str,
        user_id: str = "default",
        *,
        deadline_at: float | None = None,
        tool_ctx: ToolContext | None = None,
        budget: RunBudget | None = None,
    ) -> dict[str, Any]:
        """非流式便捷接口：汇总事件流为最终结果。"""
        return await collect(
            self.chat_stream(
                session_id,
                user_input,
                user_id,
                deadline_at=deadline_at,
                tool_ctx=tool_ctx,
                budget=budget,
            )
        )

    async def get_state(self, session_id: str) -> SessionState:
        return await self.memory.load(session_id)

    async def reset(self, session_id: str) -> bool:
        return await self.memory.clear(session_id)

    # ================================================================== 运行生命周期（V2.0）
    async def get_run(self, run_id: str) -> RunRecord | None:
        return await self.run_store.load(run_id)

    def _record_context_sources(
        self,
        run_id: str | None,
        sources: list[Any],
    ) -> None:
        if not sources:
            return
        records = [s.to_record() for s in sources]
        if run_id is not None:
            bucket = self._run_sources.setdefault(
                run_id,
                [],
            )
            seen = {
                (r["layer"], r["source_id"], r["item_id"], r["status"])
                for r in bucket
            }
            for rec in records:
                key = (rec["layer"], rec["source_id"], rec["item_id"], rec["status"])
                if key not in seen:
                    seen.add(key)
                    bucket.append(rec)
        if (tr := current_trace()) is not None:
            existing: list[dict[str, Any]] = tr.attributes.setdefault(
                "context_sources",
                [],
            )
            seen_tr = {
                (r["layer"], r["source_id"], r["item_id"], r["status"])
                for r in existing
            }
            for rec in records:
                key = (rec["layer"], rec["source_id"], rec["item_id"], rec["status"])
                if key not in seen_tr:
                    seen_tr.add(key)
                    existing.append(rec)

    def get_run_sources(self, run_id: str) -> list[dict[str, Any]]:
        """查询指定运行实际注入模型上下文的全部来源记录（深拷贝）。"""
        return copy.deepcopy(self._run_sources.get(run_id, []))

    def _record_hook_audit(
        self,
        run_id: str | None,
        invocations: tuple[Any, ...],
        errors: tuple[Any, ...],
    ) -> None:
        if errors:
            err_records = [e.to_record() for e in errors]
            if run_id is not None:
                self._run_hook_errors.setdefault(
                    run_id,
                    [],
                ).extend(err_records)
            if (tr := current_trace()) is not None:
                tr.attributes.setdefault(
                    "hook_errors",
                    [],
                ).extend(err_records)
        if invocations and (tr := current_trace()) is not None:
            tr.attributes.setdefault(
                "hook_invocations",
                [],
            ).extend(inv.to_record() for inv in invocations)

    async def _emit_hook(
        self,
        stage: HookStage,
        *,
        payload: dict[str, Any] | None = None,
        run_id: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        suppress_errors: bool = False,
    ) -> HookEmitResult:
        if not self.hooks.has_hooks(stage):
            return HookEmitResult(
                stage=stage,
                payload=dict(payload or {}),
                metadata={},
            )
        tr = current_trace()
        try:
            result = await self.hooks.emit(
                stage,
                payload=payload,
                run_id=run_id,
                session_id=session_id,
                user_id=user_id,
                trace_id=tr.trace_id if tr is not None else None,
                agent_id=self.agent_id,
                agent_version=self.agent_version,
                config_hash=self.config_hash,
                suppress_errors=suppress_errors,
            )
        except HookError as exc:
            self._record_hook_audit(
                run_id,
                exc.invocations,
                exc.errors,
            )
            raise
        self._record_hook_audit(
            run_id,
            result.invocations,
            result.errors,
        )
        return result

    def get_run_hook_errors(self, run_id: str) -> list[dict[str, Any]]:
        """查询指定运行期间记录的 Hook 异常审计列表（深拷贝）。"""
        return copy.deepcopy(self._run_hook_errors.get(run_id, []))

    async def list_runs(self, session_id: str) -> list[RunRecord]:
        return await self.run_store.list_by_session(session_id)

    async def cancel_run(
        self,
        run_id: str,
        *,
        reason: str = "cancelled",
    ) -> RunRecord:
        record, _ = await self.run_controller.request_cancel(
            run_id,
            reason=reason,
        )
        if record.phase is RunPhase.CANCELLED:
            state = await self.memory.load(record.session_id)
            if state.status == RunStatus.WAITING_APPROVAL:
                state.status = RunStatus.IDLE
                state.pending = None
                await self.memory.commit(state)
        return record

    async def _find_waiting_run_id(self, session_id: str) -> str | None:
        runs = await self.run_store.list_by_session(session_id)
        for rec in reversed(runs):
            if rec.phase is RunPhase.WAITING:
                return rec.run_id
        return None

    async def _complete_run(
        self,
        run_id: str,
        *,
        content: str,
        steps: int,
        truncated: bool,
        trace: Trace | None = None,
    ) -> None:
        result = TaskResult(
            run_id=run_id,
            outcome=TaskOutcome.SUCCEEDED,
            run_phase=RunPhase.COMPLETED,
            text=content,
            data={
                "steps": steps,
                "truncated": truncated,
            },
        )
        await self.run_lifecycle.complete(
            run_id,
            result,
            trace=trace,
        )

    async def _fail_run(
        self,
        run_id: str,
        *,
        code: str,
        message: str,
        trace: Trace | None = None,
    ) -> None:
        rec = await self.run_store.load(run_id)
        if rec is None or rec.is_terminal:
            return
        await self.run_lifecycle.fail(
            run_id,
            TaskError(
                code=code,
                message=message,
                source="engine",
                retryable=False,
            ),
            trace=trace,
            reason=code,
        )
    
    async def _guarded_run(
        self,
        name: str,
        session_id: str,
        user_id: str,
        trace_input: Any,
        body_fn: Any,
        *,
        create_run: bool = False,
        run_id: str | None = None,
        deadline_at: float | None = None,
        resume_input: ResumeInput | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """统一处理：会话与运行互斥、Trace 双向关联、生命周期落盘与异常兜底。"""
        if run_id is not None and self.run_controller.is_active(run_id):
            yield error_event(
                "run_busy",
                f"运行 {run_id} 正在恢复或执行中，请勿重复提交",
            )
            return
        if session_id in self._running:
            yield error_event(
                "session_busy",
                "该会话正在处理上一条消息，请稍后再试",
            )
            return

        trace = self.tracer.start_trace(
            name,
            session_id=session_id,
            user_id=user_id,
            input=trace_input,
        )
        if self.agent_id is not None:
            trace.attributes["agent_id"] = self.agent_id
        if self.agent_version is not None:
            trace.attributes["agent_version"] = self.agent_version
        if self.config_hash is not None:
            trace.attributes["config_hash"] = self.config_hash
        tokens = activate_trace(trace)
        self._running.add(session_id)
        error: str | None = None
        error_code: str | None = None
        active_run_id: str | None = run_id

        async def _consume(
            rid: str | None,
            tok: CancellationToken | None,
        ) -> AsyncIterator[AgentEvent]:
            nonlocal error, error_code
            yield AgentEvent(
                type=RUN_START,
                data={
                    "trace_id": trace.trace_id,
                    "session_id": session_id,
                    "run_id": rid,
                    "agent_id": self.agent_id,
                    "agent_version": self.agent_version,
                    "config_hash": self.config_hash,
                },
            )
            await self._emit_hook(
                HookStage.BEFORE_TASK,
                payload={
                    "name": name,
                    "input": trace_input,
                    "is_resume": resume_input is not None,
                },
                run_id=rid,
                session_id=session_id,
                user_id=user_id,
            )
            async for event in body_fn(
                rid,
                tok,
            ):
                if event.type == DONE:
                    after_task = await self._emit_hook(
                        HookStage.AFTER_TASK,
                        payload={
                            "outcome": "completed",
                            "content": event.data.get("content", ""),
                            "steps": event.data.get("steps", 0),
                            "truncated": event.data.get("truncated", False),
                            "usage": dict(trace.usage),
                        },
                        run_id=rid,
                        session_id=session_id,
                        user_id=user_id,
                    )
                    final_content = str(after_task.payload["content"])
                    event.data["content"] = final_content
                    if rid is not None:
                        await self._complete_run(
                            rid,
                            content=final_content,
                            steps=event.data.get("steps", 0),
                            truncated=event.data.get("truncated", False),
                            trace=trace,
                        )
                    event.data.update(
                        run_id=rid,
                        trace_id=trace.trace_id,
                        usage=dict(trace.usage),
                        duration_ms=round((time.time() - trace.start) * 1000, 1),
                    )
                    trace.output = final_content
                elif event.type == APPROVAL_REQUIRED:
                    event.data["run_id"] = rid
                    event.data["trace_id"] = trace.trace_id
                    trace.attributes["status"] = RunStatus.WAITING_APPROVAL.value
                    await self._emit_hook(
                        HookStage.AFTER_TASK,
                        payload={
                            "outcome": "waiting_approval",
                            "pending_tools": list(event.data.get("pending_tools", [])),
                            "wait_id": event.data.get("wait_id"),
                        },
                        run_id=rid,
                        session_id=session_id,
                        user_id=user_id,
                    )
                elif event.type == "error":
                    error_code = event.data.get("code") or "error"
                    error = event.data.get("message")
                yield event

        try:
            if resume_input is not None and run_id is not None:
                async with self.run_controller.resume_and_acquire(
                    run_id,
                    resume_input,
                    trace=trace,
                ) as (outcome, tok):
                    origin = outcome.record
                    if origin.agent_id is not None:
                        trace.attributes["origin_agent_id"] = origin.agent_id
                    if origin.agent_version is not None:
                        trace.attributes["origin_agent_version"] = origin.agent_version
                    if origin.config_hash is not None:
                        trace.attributes["origin_config_hash"] = origin.config_hash
                    if (
                        (origin.config_hash is not None or self.config_hash is not None)
                        and origin.config_hash != self.config_hash
                    ):
                        trace.attributes["config_version_changed"] = True
                        trace.attributes["resumed_agent_id"] = self.agent_id
                        trace.attributes["resumed_agent_version"] = self.agent_version
                        trace.attributes["resumed_config_hash"] = self.config_hash
                        logger.warning(
                            "运行 %s 跨版本恢复: 原始=%s@%s(%s), 当前=%s@%s(%s)",
                            run_id,
                            origin.agent_id,
                            origin.agent_version,
                            origin.config_hash,
                            self.agent_id,
                            self.agent_version,
                            self.config_hash,
                        )
                    async for ev in _consume(
                        run_id,
                        tok,
                    ):
                        yield ev
            elif create_run:
                state = await self.memory.load(
                    session_id,
                    user_id,
                )
                if state.status == RunStatus.WAITING_APPROVAL:
                    error_code = "approval_pending"
                    error = "approval_pending"
                    yield AgentEvent(
                        type=RUN_START,
                        data={
                            "trace_id": trace.trace_id,
                            "session_id": session_id,
                            "run_id": None,
                        },
                    )
                    yield error_event(
                        "approval_pending",
                        "该会话有待审批的高危操作，请先批准或拒绝后再继续对话",
                        pending_tools=self._pending_tools_payload(state),
                    )
                    return
                rec = await self.run_lifecycle.create_run(
                    session_id,
                    deadline_at=deadline_at,
                    trace=trace,
                    agent_id=self.agent_id,
                    agent_version=self.agent_version,
                    config_hash=self.config_hash,
                )
                active_run_id = rec.run_id
                async with self.run_controller.acquire(
                    rec.run_id,
                    trace=trace,
                ) as tok:
                    async for ev in _consume(
                        rec.run_id,
                        tok,
                    ):
                        yield ev
            else:
                async for ev in _consume(
                    None,
                    None,
                ):
                    yield ev
        except InvalidSessionId as exc:
            error_code = "invalid_session_id"
            error = str(exc)
            yield error_event(
                "invalid_session_id",
                str(exc),
            )
        except RunAlreadyActiveError as exc:
            error_code = "run_busy"
            error = str(exc)
            yield error_event(
                "run_busy",
                str(exc),
                run_id=active_run_id,
                trace_id=trace.trace_id,
            )
        except WaitMismatchError as exc:
            error_code = "wait_mismatch"
            error = str(exc)
            yield error_event(
                "wait_mismatch",
                str(exc),
                run_id=active_run_id,
                trace_id=trace.trace_id,
            )
        except RunCancelledError as exc:
            error_code = "run_cancelled"
            error = str(exc)
            yield error_event(
                "run_cancelled",
                str(exc),
                run_id=active_run_id,
                trace_id=trace.trace_id,
            )
        except RunDeadlineExceededError as exc:
            error_code = "run_deadline_exceeded"
            error = str(exc)
            yield error_event(
                "run_deadline_exceeded",
                str(exc),
                run_id=active_run_id,
                trace_id=trace.trace_id,
            )
        except DataPolicyViolationError as exc:
            error_code = "data_policy_blocked"
            error = str(exc)
            if active_run_id is not None:
                await self._fail_run(
                    active_run_id,
                    code="data_policy_blocked",
                    message=str(exc),
                    trace=trace,
                )
            yield error_event(
                "data_policy_blocked",
                str(exc),
                run_id=active_run_id,
                trace_id=trace.trace_id,
            )
        except LLMError as exc:
            error_code = "llm_error"
            error = str(exc)
            if active_run_id is not None:
                await self._fail_run(
                    active_run_id,
                    code="llm_error",
                    message=str(exc),
                    trace=trace,
                )
            logger.error("模型调用失败: %s", exc)
            yield error_event(
                "llm_error",
                f"模型服务暂时不可用：{exc}",
                run_id=active_run_id,
                trace_id=trace.trace_id,
            )
        except BudgetExceededError as exc:
            error_code = "budget_exceeded"
            error = str(exc)
            if active_run_id is not None:
                await self._fail_run(
                    active_run_id,
                    code="budget_exceeded",
                    message=str(exc),
                    trace=trace,
                )
            yield error_event(
                "budget_exceeded",
                str(exc),
                run_id=active_run_id,
                trace_id=trace.trace_id,
                dimension=exc.dimension,
                limit=exc.limit,
                used=exc.used,
            )
        except LoopTrippedError as exc:
            error_code = "loop_guard_tripped"
            error = str(exc)
            if active_run_id is not None:
                await self._fail_run(
                    active_run_id,
                    code="loop_guard_tripped",
                    message=str(exc),
                    trace=trace,
                )
            yield error_event(
                "loop_guard_tripped",
                str(exc),
                run_id=active_run_id,
                trace_id=trace.trace_id,
                violations=exc.violations,
                max_violations=exc.max_violations,
            )
        except HookBlockedError as exc:
            error_code = exc.code
            error = str(exc)
            if active_run_id is not None:
                await self._fail_run(
                    active_run_id,
                    code=exc.code,
                    message=error,
                    trace=trace,
                )
            yield error_event(
                exc.code,
                error,
                run_id=active_run_id,
                trace_id=trace.trace_id,
                hook_name=exc.hook_name,
                stage=exc.stage,
            )
        except HookExecutionError as exc:
            error_code = "hook_error"
            error = str(exc)
            if active_run_id is not None:
                await self._fail_run(
                    active_run_id,
                    code="hook_error",
                    message=error,
                    trace=trace,
                )
            yield error_event(
                "hook_error",
                error,
                run_id=active_run_id,
                trace_id=trace.trace_id,
                hook_name=exc.hook_name,
                stage=exc.stage,
                cause_type=exc.cause_type,
            )
        except Exception as exc:
            error_code = "internal_error"
            error = f"{type(exc).__name__}: {exc}"
            if active_run_id is not None:
                await self._fail_run(
                    active_run_id,
                    code="internal_error",
                    message=error,
                    trace=trace,
                )
            logger.exception("Agent 运行异常")
            yield error_event(
                "internal_error",
                error,
                run_id=active_run_id,
                trace_id=trace.trace_id,
            )
        finally:
            if error is not None:
                await self._emit_hook(
                    HookStage.ON_ERROR,
                    payload={
                        "code": error_code or "error",
                        "message": error,
                    },
                    run_id=active_run_id,
                    session_id=session_id,
                    user_id=user_id,
                    suppress_errors=True,
                )
            self._running.discard(session_id)
            self.tracer.finish_trace(
                trace,
                error=error,
            )
            deactivate_trace(tokens)

    # ================================================================== 对话主体
    async def _chat_body(
        self,
        session_id: str,
        user_id: str,
        text: str,
        *,
        run_id: str | None = None,
        token: CancellationToken | None = None,
        tool_ctx: ToolContext | None = None,
        budget: RunBudget | None = None,
    ) -> AsyncIterator[AgentEvent]:
        state = await self.memory.load(
            session_id,
            user_id,
        )
        if state.status == RunStatus.WAITING_APPROVAL:
            yield error_event(
                "approval_pending",
                "该会话有待审批的高危操作，请先批准或拒绝后再继续对话",
                pending_tools=self._pending_tools_payload(state),
            )
            return
        state.user_id = user_id
        # 在工作副本上推进，整轮成功后才一次性提交，保证事务原子性
        working = list(state.messages)
        working.append(
            Message(
                role=USER,
                content=text,
            )
        )
        tracker = BudgetTracker(budget or self.default_budget)
        async for event in self._run_loop(
            state,
            working,
            start_step=1,
            guard=LoopGuard(),
            query=text,
            run_id=run_id,
            token=token,
            tool_ctx=tool_ctx,
            tracker=tracker,
        ):
            yield event

    async def _resume_body(
        self,
        session_id: str,
        user_id: str,
        approve: bool | None,
        decisions: dict[str, bool] | None,
        *,
        run_id: str | None = None,
        token: CancellationToken | None = None,
        tool_ctx: ToolContext | None = None,
        budget: RunBudget | None = None,
    ) -> AsyncIterator[AgentEvent]:
        state = await self.memory.load(
            session_id,
            user_id,
        )
        pending = state.pending
        if state.status != RunStatus.WAITING_APPROVAL or pending is None:
            yield error_event(
                "no_pending_approval",
                "该会话没有待审批的操作",
            )
            return
        working = list(state.messages)
        last = working[-1] if working else None
        if last is None or last.role != ASSISTANT or not last.tool_calls:
            yield error_event(
                "corrupted_checkpoint",
                "检查点数据异常：未找到待执行的工具调用",
            )
            return

        decisions = decisions or {}
        if approve is None and not all(cid in decisions for cid in pending.tool_call_ids):
            yield error_event(
                "decision_required",
                "请为每个待审批操作给出批准/拒绝决定",
                pending_tools=self._pending_tools_payload(state),
            )
            return
        rejected = {
            cid
            for cid in pending.tool_call_ids
            if not decisions.get(
                cid,
                bool(approve),
            )
        }
        approved = [cid for cid in pending.tool_call_ids if cid not in rejected]
        yield AgentEvent(
            type=APPROVAL_RESOLVED,
            data={
                "approved": approved,
                "rejected": sorted(rejected),
            },
        )

        guard = LoopGuard(seen=pending.seen_signatures)
        tracker = BudgetTracker(budget or self.default_budget)
        state.status = RunStatus.IDLE
        state.pending = None
        if run_id is not None:
            await self.run_controller.update_checkpoint(
                run_id,
                {
                    "step": pending.step,
                    "stage": "resume_tools",
                    "budget": tracker.snapshot(),
                },
                token=token,
            )
        with span(
            "step",
            f"step-{pending.step}-resume",
        ):
            async for event in self._execute_calls(
                last.tool_calls,
                working,
                state,
                blocked=set(pending.blocked_ids),
                rejected=rejected,
                run_id=run_id,
                tool_ctx=tool_ctx,
                invocation_source="approval_resume",
                token=token,
                tracker=tracker,
            ):
                yield event
        # 已产生副作用，立即落盘检查点，防止后续步骤失败导致重复执行已批准动作
        state.messages = list(working)
        await self.memory.commit(state)

        query = next(
            (m.content or "" for m in reversed(working) if m.role == USER),
            "",
        )
        async for event in self._run_loop(
            state,
            working,
            start_step=pending.step + 1,
            guard=guard,
            query=query,
            run_id=run_id,
            token=token,
            tool_ctx=tool_ctx,
            tracker=tracker,
        ):
            yield event

    # ================================================================== ReAct 循环
    async def _run_loop(
        self,
        state: SessionState,
        working: list[Message],
        *,
        start_step: int,
        guard: LoopGuard,
        query: str,
        run_id: str | None = None,
        token: CancellationToken | None = None,
        tool_ctx: ToolContext | None = None,
        tracker: BudgetTracker | None = None,
    ) -> AsyncIterator[AgentEvent]:
        loop_ctx = self._build_tool_context(
            state,
            run_id=run_id,
            base_ctx=tool_ctx,
            invocation_source="direct",
        )
        tools = self.executor.openai_schemas(ctx=loop_ctx)
        access_scope = AccessScope.from_tool_context(loop_ctx)
        step = start_step - 1
        for step in range(start_step, self.max_steps + 1):

            if run_id is not None:
                checkpoint_data: dict[str, Any] = {
                    "step": step,
                    "stage": "llm",
                }
                if tracker is not None:
                    checkpoint_data["budget"] = tracker.snapshot()
                await self.run_controller.update_checkpoint(
                    run_id,
                    checkpoint_data,
                    token=token,
                )

            with span(
                "step",
                f"step-{step}",
            ):
                yield AgentEvent(
                    type=STEP_START,
                    data={"step": step},
                )
                assistant: Message | None = None
                async for event in self._call_llm(
                    state,
                    working,
                    query,
                    tools,
                    token=token,
                    tracker=tracker,
                    run_id=run_id,
                    access_scope=access_scope,
                ):
                    if isinstance(event, Message):
                        assistant = event
                    else:
                        yield event
                assert assistant is not None
                working.append(assistant)

                if not assistant.tool_calls:
                    await self._commit_idle(
                        state,
                        working,
                    )
                    done_data: dict[str, Any] = {
                        "content": assistant.content or "",
                        "steps": step,
                        "truncated": False,
                    }
                    if tracker is not None:
                        done_data["budget"] = tracker.snapshot()
                    yield AgentEvent(
                        type=DONE,
                        data=done_data,
                    )
                    return

                blocked = guard.check(assistant.tool_calls)
                if blocked:
                    logger.warning(
                        "检测到重复工具调用 %d 个（累计违规 %d 次）",
                        len(blocked),
                        guard.violations,
                    )

                high_risk = [
                    tc
                    for tc in assistant.tool_calls
                    if tc.id not in blocked
                    and self.executor.is_high_risk(tc.name)
                    and self.executor.authorize(
                        tc.name,
                        loop_ctx,
                    ).allowed
                ]
                if high_risk:
                    state.messages = list(working)
                    state.status = RunStatus.WAITING_APPROVAL
                    state.pending = PendingApproval(
                        step=step,
                        tool_call_ids=[tc.id for tc in high_risk],
                        blocked_ids=sorted(blocked),
                        seen_signatures=sorted(guard.seen),
                    )
                    await self.memory.commit(state)
                    pending_tools = self._pending_tools_payload(state)
                    wait_id: str | None = None
                    if run_id is not None:
                        wait = WaitRecord.from_pending_approval(
                            state.pending,
                            pending_tools=pending_tools,
                        )
                        await self.run_wait.suspend(
                            run_id,
                            wait,
                            trace=current_trace(),
                        )
                        wait_id = wait.wait_id
                    yield AgentEvent(
                        type=APPROVAL_REQUIRED,
                        data={
                            "step": step,
                            "pending_tools": pending_tools,
                            "content": assistant.content or "",
                            "wait_id": wait_id,
                        },
                    )
                    return

                async for event in self._execute_calls(
                    assistant.tool_calls,
                    working,
                    state,
                    blocked=blocked,
                    run_id=run_id,
                    tool_ctx=loop_ctx,
                    invocation_source="direct",
                    token=token,
                    tracker=tracker,
                ):
                    yield event

                if guard.tripped:
                    if tracker is not None and tracker.budget.fail_on_loop_trip:
                        raise LoopTrippedError(
                            guard.violations,
                            guard.max_violations,
                        )
                    logger.warning("重复调用次数达到上限，强制收尾")
                    break

        # 步数耗尽或护栏熔断：缴械（tools=None）再请求一次，强制模型总结收尾
        with span(
            "step",
            "finalize",
        ):
            yield AgentEvent(
                type=STEP_START,
                data={
                    "step": step + 1,
                    "finalize": True,
                },
            )
            assistant = None
            async for event in self._call_llm(
                state,
                working,
                query,
                tools=None,
                extra_notice=FINALIZE_NOTICE,
                token=token,
                tracker=tracker,
                run_id=run_id,
                access_scope=access_scope,
            ):
                if isinstance(event, Message):
                    assistant = event
                else:
                    yield event
            assert assistant is not None
            # 防御性清空 tool_calls，确保落盘历史 100% 合法闭合
            assistant.tool_calls = []
            working.append(assistant)
            await self._commit_idle(
                state,
                working,
            )
            final_data: dict[str, Any] = {
                "content": assistant.content or "",
                "steps": step + 1,
                "truncated": True,
            }
            if tracker is not None:
                final_data["budget"] = tracker.snapshot()
            yield AgentEvent(
                type=DONE,
                data=final_data,
            )

    async def resume(
        self,
        session_id: str,
        approve: bool | None = None,
        decisions: dict[str, bool] | None = None,
        user_id: str = "default",
        *,
        tool_ctx: ToolContext | None = None,
        budget: RunBudget | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """V1.0 兼容入口：按 session_id 对挂起的高危工具审批恢复，并同步推进对应 RunRecord。"""
        waiting_run_id: str | None = None
        resume_input: ResumeInput | None = None
        if session_id not in self._running:
            try:
                state = await self.memory.load(
                    session_id,
                    user_id,
                )
            except InvalidSessionId:
                state = None
            if (
                state is not None
                and state.status == RunStatus.WAITING_APPROVAL
                and state.pending is not None
            ):
                raw_decisions = decisions or {}
                if approve is not None or all(
                    cid in raw_decisions for cid in state.pending.tool_call_ids
                ):
                    waiting_run_id = await self._find_waiting_run_id(session_id)
                    if waiting_run_id is not None:
                        rec = await self.run_store.load(waiting_run_id)
                        wait = get_pending_wait(rec) if rec is not None else None
                        if wait is not None and wait.kind is WaitKind.APPROVAL:
                            resolved = {
                                cid: bool(
                                    raw_decisions.get(
                                        cid,
                                        bool(approve),
                                    )
                                )
                                for cid in state.pending.tool_call_ids
                            }
                            resume_input = ResumeInput(
                                wait_id=wait.wait_id,
                                kind=WaitKind.APPROVAL,
                                payload={"decisions": resolved},
                            )
        async for event in self._guarded_run(
            name="agent.resume",
            session_id=session_id,
            user_id=user_id,
            trace_input={
                "approve": approve,
                "decisions": decisions,
            },
            run_id=waiting_run_id if resume_input is not None else None,
            resume_input=resume_input,
            body_fn=lambda rid, tok: self._resume_body(
                session_id,
                user_id,
                approve,
                decisions,
                run_id=rid,
                token=tok,
                tool_ctx=tool_ctx,
                budget=budget,
            ),
        ):
            yield event

    async def resume_run(
        self,
        run_id: str,
        *,
        approve: bool | None = None,
        decisions: dict[str, bool] | None = None,
        user_id: str = "default",
        tool_ctx: ToolContext | None = None,
        budget: RunBudget | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """V2.0 入口：按 run_id 跨重启恢复挂起中的审批运行并绑定同一 run_id。"""
        if self.run_controller.is_active(run_id):
            yield error_event(
                "run_busy",
                f"运行 {run_id} 正在恢复或执行中，请勿重复提交",
                run_id=run_id,
            )
            return
        record = await self.run_store.load(run_id)
        if record is None:
            yield error_event(
                "run_not_found",
                f"未找到运行记录: {run_id}",
                run_id=run_id,
            )
            return
        wait = get_pending_wait(record)
        if record.phase is not RunPhase.WAITING or wait is None:
            yield error_event(
                "wait_mismatch",
                f"运行 {run_id} 当前处于 {record.phase.value}，无法唤醒",
                run_id=run_id,
            )
            return
        if wait.kind is not WaitKind.APPROVAL:
            yield error_event(
                "wait_mismatch",
                f"当前引擎入口仅支持恢复 APPROVAL 等待，实际为 {wait.kind.value}",
                run_id=run_id,
            )
            return
        expected_ids = wait.payload["tool_call_ids"]
        raw_decisions = decisions or {}
        if approve is None and not all(cid in raw_decisions for cid in expected_ids):
            yield error_event(
                "decision_required",
                "请为每个待审批操作给出批准/拒绝决定",
                run_id=run_id,
            )
            return
        resolved = {
            cid: bool(
                raw_decisions.get(
                    cid,
                    bool(approve),
                )
            )
            for cid in expected_ids
        }
        resume_input = ResumeInput(
            wait_id=wait.wait_id,
            kind=WaitKind.APPROVAL,
            payload={"decisions": resolved},
        )
        async for event in self._guarded_run(
            name="agent.resume",
            session_id=record.session_id,
            user_id=user_id,
            trace_input={
                "run_id": run_id,
                "approve": approve,
                "decisions": resolved,
            },
            run_id=run_id,
            resume_input=resume_input,
            body_fn=lambda rid, tok: self._resume_body(
                record.session_id,
                user_id,
                approve,
                resolved,
                run_id=rid,
                token=tok,
                tool_ctx=tool_ctx,
                budget=budget,
            ),
        ):
            yield event

async def collect(events: AsyncIterator[AgentEvent]) -> dict[str, Any]:
    """把事件流汇总为一个结果字典（用于非流式接口、评测与测试）。"""
    result: dict[str, Any] = {
        "status": "error",
        "content": "",
        "tool_calls": [],
        "tool_results": [],
        "pending_tools": [],
        "error": None,
        "trace_id": None,
        "steps": 0,
        "usage": {},
        "trace_id": None,
        "run_id": None,
        "wait_id": None,
        "steps": 0,
        "usage": {},
    }
    parts: list[str] = []
    async for ev in events:
        data = ev.data
        if ev.type == RUN_START:
            result["trace_id"] = data.get("trace_id")
            result["run_id"] = data.get("run_id")
        elif ev.type == CONTENT_DELTA:
            parts.append(data["delta"])
        elif ev.type == TOOL_CALL_START:
            result["tool_calls"].append(
                {
                    "tool_call_id": data["tool_call_id"],
                    "name": data["name"],
                    "arguments": data["arguments"],
                    "status": data["status"],
                }
            )
        elif ev.type == TOOL_CALL_RESULT:
            result["tool_results"].append(data)
        elif ev.type == APPROVAL_REQUIRED:
            result.update(
                status="waiting_approval",
                pending_tools=data["pending_tools"],
                wait_id=data.get("wait_id"),
            )
        elif ev.type == DONE:
            result.update(
                status="done",
                content=data["content"],
                steps=data["steps"],
                usage=data.get("usage", {}),
                truncated=data.get("truncated", False),
                duration_ms=data.get("duration_ms"),
            )
        elif ev.type == "error":
            result.update(
                status="error",
                error={
                    "code": data.get("code"),
                    "message": data.get("message"),
                },
            )
    if result["status"] != "done":
        result["content"] = "".join(parts)
    return result