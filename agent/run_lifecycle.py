"""运行生命周期管理：合法状态转移、Trace 双向关联、终态结果锁定与事件输出。"""
from __future__ import annotations

import copy
import time
from typing import TYPE_CHECKING, Any

from agent.observability.tracer import Trace, Tracer, current_trace_id
from agent.result import TaskError, TaskOutcome, TaskResult
from agent.run_state import RunPhase, RunRecord
from agent.run_store import RunStore

if TYPE_CHECKING:
    from agent.engine.events import AgentEvent

RUN_PHASE_CHANGED = "run_phase_changed"

TERMINAL_PHASES: frozenset[RunPhase] = frozenset(
    {
        RunPhase.COMPLETED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
    }
)

ALLOWED_PHASE_TRANSITIONS: dict[RunPhase, frozenset[RunPhase]] = {
    RunPhase.CREATED: frozenset(
        {
            RunPhase.RUNNING,
            RunPhase.FAILED,
            RunPhase.CANCELLED,
        }
    ),
    RunPhase.RUNNING: frozenset(
        {
            RunPhase.WAITING,
            RunPhase.COMPLETED,
            RunPhase.FAILED,
            RunPhase.CANCELLED,
        }
    ),
    RunPhase.WAITING: frozenset(
        {
            RunPhase.RUNNING,
            RunPhase.FAILED,
            RunPhase.CANCELLED,
        }
    ),
    RunPhase.COMPLETED: frozenset(),
    RunPhase.FAILED: frozenset(),
    RunPhase.CANCELLED: frozenset(),
}

class InvalidPhaseTransitionError(RuntimeError):
    """运行试图执行非法状态转移（如跳步或篡改已终结运行）时抛出。"""

    def __init__(
        self,
        run_id: str,
        from_phase: RunPhase,
        to_phase: RunPhase,
        reason: str = "",
    ) -> None:
        self.run_id = run_id
        self.from_phase = from_phase
        self.to_phase = to_phase
        self.reason = reason
        detail = f"（{reason}）" if reason else ""
        super().__init__(
            f"运行 {run_id} 不允许从 {from_phase.value} 转移到 {to_phase.value}{detail}"
        )

def can_transition(
    from_phase: RunPhase,
    to_phase: RunPhase,
) -> bool:
    """检查从 from_phase 到 to_phase 是否在状态机白名单中。"""
    return to_phase in ALLOWED_PHASE_TRANSITIONS.get(
        from_phase,
        frozenset(),
    )

def bind_trace(
    record: RunRecord,
    trace: Trace,
) -> None:
    """双向绑定 RunRecord 与 Trace：Trace 记 run_id，RunRecord 按序收集 trace_id。"""
    trace.attributes["run_id"] = record.run_id
    if not trace.session_id:
        trace.session_id = record.session_id
    if trace.trace_id not in record.trace_ids:
        record.trace_ids.append(trace.trace_id)

def start_run_trace(
    tracer: Tracer,
    record: RunRecord,
    *,
    name: str = "agent.run",
    user_id: str = "",
    input: Any = None,
) -> Trace:
    """为指定运行开启一条新的执行 Trace，并自动完成双向关联。"""
    trace = tracer.start_trace(
        name,
        session_id=record.session_id,
        user_id=user_id,
        input=input,
    )
    bind_trace(
        record,
        trace,
    )
    return trace

def get_run_result(record: RunRecord) -> TaskResult | None:
    """从运行记录中还原强类型 TaskResult；未结束或无结果返回 None。"""
    if record.result is None:
        return None
    return TaskResult.from_record(record.result)


def _active_trace_id() -> str | None:
    tid = current_trace_id()
    return None if not tid or tid == "-" else tid

def phase_changed_event(
    record: RunRecord,
    *,
    from_phase: RunPhase,
    to_phase: RunPhase,
    reason: str = "",
    trace_id: str | None = None,
) -> AgentEvent:
    """构造标准化的状态转移事件，供 CLI / SSE / 审计消费者订阅。"""
    effective_trace_id = trace_id or _active_trace_id() or record.latest_trace_id
    from agent.engine.events import AgentEvent

    return AgentEvent(
        type=RUN_PHASE_CHANGED,
        data={
            "run_id": record.run_id,
            "session_id": record.session_id,
            "from_phase": from_phase.value,
            "to_phase": to_phase.value,
            "trace_id": effective_trace_id,
            "reason": reason,
            "updated_at": record.updated_at,
            "is_terminal": record.is_terminal,
        },
    )

class RunLifecycle:
    """运行生命周期协调器：校验转移、绑定 Trace、锁定终态结果并原子持久化。"""

    def __init__(self, store: RunStore) -> None:
        self.store = store

    async def create_run(
        self,
        session_id: str,
        *,
        run_id: str | None = None,
        deadline_at: float | None = None,
        trace: Trace | None = None,
        agent_id: str | None = None,
        agent_version: str | None = None,
        config_hash: str | None = None,
    ) -> RunRecord:
        """创建一条处于 CREATED 阶段的新运行并持久化（冻结写入配置版本）。"""
        if run_id is not None:
            record = RunRecord(
                session_id=session_id,
                run_id=run_id,
                deadline_at=deadline_at,
                agent_id=agent_id,
                agent_version=agent_version,
                config_hash=config_hash,
            )
        else:
            record = RunRecord(
                session_id=session_id,
                deadline_at=deadline_at,
                agent_id=agent_id,
                agent_version=agent_version,
                config_hash=config_hash,
            )
        if trace is not None:
            bind_trace(
                record,
                trace,
            )
        await self.store.save(record)
        return record

    async def transition(
        self,
        run_id: str,
        to_phase: RunPhase,
        *,
        result: TaskResult | None = None,
        trace: Trace | None = None,
        reason: str = "",
        pending_wait: dict[str, Any] | None = None,
    ) -> tuple[RunRecord, AgentEvent]:
        """执行受控状态转移：严格校验路径与终态结果，落盘后返回最新记录和事件。"""
        record = await self.store.get(run_id)
        from_phase = record.phase
        if not can_transition(
            from_phase,
            to_phase,
        ):
            why = (
                "运行已进入终态，结果已锁定"
                if from_phase in TERMINAL_PHASES
                else "不在允许的状态转移路径中"
            )
            raise InvalidPhaseTransitionError(
                record.run_id,
                from_phase,
                to_phase,
                reason=why,
            )

        if to_phase in TERMINAL_PHASES:
            if result is None:
                raise ValueError(f"进入终态 {to_phase.value} 时必须提供 TaskResult")
            if result.run_id != record.run_id:
                raise ValueError(
                    f"结果 run_id({result.run_id}) 与当前运行({record.run_id})不匹配"
                )
            if result.run_phase is not to_phase:
                raise ValueError(
                    f"结果阶段({result.run_phase.value})与目标终态({to_phase.value})不一致"
                )
        elif result is not None:
            raise ValueError(f"非终态 {to_phase.value} 不能提前绑定最终 TaskResult")
        if to_phase is not RunPhase.WAITING and pending_wait is not None:
            raise ValueError(f"非等待阶段 {to_phase.value} 不能绑定 pending_wait")
        if trace is not None:
            bind_trace(
                record,
                trace,
            )

        now = time.time()
        record.phase = to_phase
        record.updated_at = now
        if to_phase in TERMINAL_PHASES and result is not None:
            record.finished_at = now
            record.result = result.to_record()
        if to_phase is RunPhase.WAITING:
            record.pending_wait = (
                copy.deepcopy(pending_wait)
                if pending_wait is not None
                else None
            )
        else:
            record.pending_wait = None
        await self.store.save(record)
        event = phase_changed_event(
            record,
            from_phase=from_phase,
            to_phase=to_phase,
            reason=reason,
            trace_id=trace.trace_id if trace is not None else None,
        )
        return record, event

    async def start(
        self,
        run_id: str,
        *,
        trace: Trace | None = None,
        reason: str = "start",
    ) -> tuple[RunRecord, AgentEvent]:
        """从 CREATED 启动运行，或从 WAITING 恢复运行。"""
        return await self.transition(
            run_id,
            RunPhase.RUNNING,
            trace=trace,
            reason=reason,
        )

    async def pause(
        self,
        run_id: str,
        *,
        reason: str = "waiting",
        pending_wait: dict[str, Any] | None = None,  # ← 新增
        trace: Trace | None = None,
    ) -> tuple[RunRecord, AgentEvent]:
        """将运行中的任务挂起进入 WAITING。"""
        return await self.transition(
            run_id,
            RunPhase.WAITING,
            pending_wait=pending_wait,               # ← 新增
            trace=trace,
            reason=reason,
        )

    async def complete(
        self,
        run_id: str,
        result: TaskResult,
        *,
        trace: Trace | None = None,
        reason: str = "completed",
    ) -> tuple[RunRecord, AgentEvent]:
        """程序正常执行完毕进入 COMPLETED，并锁定业务结果（允许 SUCCEEDED/PARTIAL/FAILED/NEEDS_VERIFICATION）。"""
        return await self.transition(
            run_id,
            RunPhase.COMPLETED,
            result=result,
            trace=trace,
            reason=reason,
        )

    async def fail(
        self,
        run_id: str,
        error: TaskError,
        *,
        trace: Trace | None = None,
        reason: str = "failed",
    ) -> tuple[RunRecord, AgentEvent]:
        """因不可恢复异常终止进入 FAILED，并自动构造结构化失败结果。"""
        result = TaskResult(
            run_id=run_id,
            outcome=TaskOutcome.FAILED,
            run_phase=RunPhase.FAILED,
            error=error,
        )
        return await self.transition(
            run_id,
            RunPhase.FAILED,
            result=result,
            trace=trace,
            reason=reason,
        )

    async def cancel(
        self,
        run_id: str,
        *,
        reason: str = "cancelled",
        trace: Trace | None = None,
    ) -> tuple[RunRecord, AgentEvent]:
        """取消运行（支持在 CREATED / RUNNING / WAITING 任一非终态取消）并固化取消结果。"""
        message = reason.strip() or "运行已取消"
        result = TaskResult(
            run_id=run_id,
            outcome=TaskOutcome.FAILED,
            run_phase=RunPhase.CANCELLED,
            error=TaskError(
                code="run_cancelled",
                message=message,
                source="lifecycle",
                retryable=False,
            ),
        )
        return await self.transition(
            run_id,
            RunPhase.CANCELLED,
            result=result,
            trace=trace,
            reason=reason,
        )