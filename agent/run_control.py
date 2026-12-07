"""运行并发与中断控制：取消令牌、截止时间检查、执行权互斥与检查点更新。"""
from __future__ import annotations

import asyncio
import copy
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncIterator

from agent.observability.tracer import Trace
from agent.result import TaskError
from agent.run_lifecycle import RunLifecycle
from agent.run_state import RunPhase, RunRecord
from agent.run_wait import ResumeInput, ResumeOutcome, RunWaitManager

if TYPE_CHECKING:
    from agent.engine.events import AgentEvent


class RunAlreadyActiveError(RuntimeError):
    """同一 run_id 已有活跃执行权时抛出，阻止并发重复启动或重复恢复。"""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(f"运行 {run_id} 正在执行中，拒绝重复获取执行权")


class RunCancelledError(RuntimeError):
    """运行在执行期间收到取消请求并在检查点响应中止时抛出。"""

    def __init__(
        self,
        run_id: str,
        reason: str = "cancelled",
    ) -> None:
        self.run_id = run_id
        self.reason = reason.strip() or "cancelled"
        super().__init__(f"运行 {run_id} 已取消: {self.reason}")


class RunDeadlineExceededError(TimeoutError):
    """运行超过预定截止时间 deadline_at 时抛出。"""

    def __init__(
        self,
        run_id: str,
        deadline_at: float,
    ) -> None:
        self.run_id = run_id
        self.deadline_at = deadline_at
        super().__init__(f"运行 {run_id} 已超过截止时间 {deadline_at:.3f}")


class CancellationToken:
    """单次运行期间的内存协作令牌：承载取消信号与截止时间检查。"""

    def __init__(
        self,
        run_id: str,
        *,
        deadline_at: float | None = None,
    ) -> None:
        self.run_id = run_id
        self.deadline_at = deadline_at
        self._event = asyncio.Event()
        self.reason = ""

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def request_cancel(self, reason: str = "cancelled") -> None:
        """点亮取消信号灯（幂等：仅保留首次有效取消原因）。"""
        if not self._event.is_set():
            self.reason = reason.strip() or "cancelled"
            self._event.set()

    def remaining_seconds(self, now: float | None = None) -> float | None:
        """返回距 deadline_at 的剩余秒数；无截止返回 None，已超期返回 0.0。"""
        if self.deadline_at is None:
            return None
        current = time.time() if now is None else now
        return max(
            0.0,
            self.deadline_at - current,
        )

    def is_expired(self, now: float | None = None) -> bool:
        if self.deadline_at is None:
            return False
        current = time.time() if now is None else now
        return current > self.deadline_at

    def check(self, now: float | None = None) -> None:
        """协作式安全检查点：优先响应取消，其次响应超时截止。"""
        if self.is_cancelled:
            raise RunCancelledError(
                self.run_id,
                self.reason,
            )
        if self.is_expired(now):
            assert self.deadline_at is not None
            raise RunDeadlineExceededError(
                self.run_id,
                self.deadline_at,
            )

    async def wait_cancelled(self) -> str:
        """挂起等待取消信号到来，供可取消的异步步骤使用。"""
        await self._event.wait()
        return self.reason

class RunController:
    """运行并发与中断总控器：互斥执行权、协作/挂起取消、截止时间与检查点更新。"""

    def __init__(
        self,
        lifecycle: RunLifecycle,
        wait_manager: RunWaitManager | None = None,
    ) -> None:
        self.lifecycle = lifecycle
        self.wait_manager = wait_manager
        self._locks: dict[str, asyncio.Lock] = {}
        self._active_tokens: dict[str, CancellationToken] = {}

    def _lock(self, run_id: str) -> asyncio.Lock:
        return self._locks.setdefault(
            run_id,
            asyncio.Lock(),
        )

    def is_active(self, run_id: str) -> bool:
        return run_id in self._active_tokens

    def active_token(self, run_id: str) -> CancellationToken | None:
        return self._active_tokens.get(run_id)

    async def _fail_deadline(
        self,
        run_id: str,
        deadline_at: float,
        *,
        trace: Trace | None = None,
    ) -> tuple[RunRecord, AgentEvent]:
        return await self.lifecycle.fail(
            run_id,
            TaskError(
                code="run_deadline_exceeded",
                message=f"运行 {run_id} 已超过截止时间 {deadline_at:.3f}",
                source="controller",
                retryable=False,
            ),
            trace=trace,
            reason="deadline_exceeded",
        )

    async def _check_deadline_locked(
        self,
        record: RunRecord,
        *,
        now: float | None = None,
        trace: Trace | None = None,
    ) -> None:
        if record.deadline_at is None:
            return
        current = time.time() if now is None else now
        if current > record.deadline_at:
            if not record.is_terminal:
                await self._fail_deadline(
                    record.run_id,
                    record.deadline_at,
                    trace=trace,
                )
            raise RunDeadlineExceededError(
                record.run_id,
                record.deadline_at,
            )

    @asynccontextmanager
    async def _hold_execution(
        self,
        run_id: str,
        token: CancellationToken,
        *,
        trace: Trace | None = None,
    ) -> AsyncIterator[CancellationToken]:
        try:
            yield token
        except RunCancelledError as exc:
            async with self._lock(run_id):
                rec = await self.lifecycle.store.get(run_id)
                if not rec.is_terminal:
                    await self.lifecycle.cancel(
                        run_id,
                        reason=exc.reason,
                        trace=trace,
                    )
            raise
        except RunDeadlineExceededError as exc:
            async with self._lock(run_id):
                rec = await self.lifecycle.store.get(run_id)
                if not rec.is_terminal:
                    await self._fail_deadline(
                        run_id,
                        exc.deadline_at,
                        trace=trace,
                    )
            raise
        finally:
            self._active_tokens.pop(
                run_id,
                None,
            )

    @asynccontextmanager
    async def acquire(
        self,
        run_id: str,
        *,
        trace: Trace | None = None,
        reason: str = "start",
        now: float | None = None,
    ) -> AsyncIterator[CancellationToken]:
        async with self._lock(run_id):
            if run_id in self._active_tokens:
                raise RunAlreadyActiveError(run_id)
            record = await self.lifecycle.store.get(run_id)
            await self._check_deadline_locked(
                record,
                now=now,
                trace=trace,
            )
            if record.phase is not RunPhase.RUNNING:
                record, _ = await self.lifecycle.start(
                    run_id,
                    trace=trace,
                    reason=reason,
                )
            token = CancellationToken(
                run_id,
                deadline_at=record.deadline_at,
            )
            self._active_tokens[run_id] = token

        async with self._hold_execution(
            run_id,
            token,
            trace=trace,
        ) as active:
            yield active

    @asynccontextmanager
    async def resume_and_acquire(
        self,
        run_id: str,
        resume_input: ResumeInput,
        *,
        trace: Trace | None = None,
        reason: str = "",
        now: float | None = None,
    ) -> AsyncIterator[tuple[ResumeOutcome, CancellationToken]]:
        if self.wait_manager is None:
            raise RuntimeError("RunController 未配置 wait_manager，无法执行唤醒")
        async with self._lock(run_id):
            if run_id in self._active_tokens:
                raise RunAlreadyActiveError(run_id)
            record = await self.lifecycle.store.get(run_id)
            await self._check_deadline_locked(
                record,
                now=now,
                trace=trace,
            )
            outcome = await self.wait_manager.resume(
                run_id,
                resume_input,
                reason=reason,
                trace=trace,
                now=now,
            )
            token = CancellationToken(
                run_id,
                deadline_at=outcome.record.deadline_at,
            )
            self._active_tokens[run_id] = token

        async with self._hold_execution(
            run_id,
            token,
            trace=trace,
        ) as active:
            yield outcome, active

    async def request_cancel(
        self,
        run_id: str,
        *,
        reason: str = "cancelled",
        trace: Trace | None = None,
    ) -> tuple[RunRecord, AgentEvent | None]:
        async with self._lock(run_id):
            token = self._active_tokens.get(run_id)
            if token is not None:
                token.request_cancel(reason)
                return await self.lifecycle.store.get(run_id), None
            return await self.lifecycle.cancel(
                run_id,
                reason=reason,
                trace=trace,
            )

    async def update_checkpoint(
        self,
        run_id: str,
        checkpoint: dict[str, Any],
        *,
        token: CancellationToken | None = None,
        now: float | None = None,
    ) -> RunRecord:
        if not isinstance(checkpoint, dict):
            raise ValueError("checkpoint 必须是字典对象")
        if token is not None:
            token.check(now=now)
        async with self._lock(run_id):
            record = await self.lifecycle.store.get(run_id)
            if record.is_terminal:
                raise RuntimeError(f"运行 {run_id} 已终结({record.phase.value})，无法更新检查点")
            current = time.time() if now is None else now
            if record.deadline_at is not None and current > record.deadline_at:
                raise RunDeadlineExceededError(
                    run_id,
                    record.deadline_at,
                )
            record.checkpoint = copy.deepcopy(checkpoint)
            record.updated_at = current
            await self.lifecycle.store.save(record)
            return record

    async def enforce_deadline(
        self,
        run_id: str,
        *,
        now: float | None = None,
        trace: Trace | None = None,
    ) -> RunRecord:
        async with self._lock(run_id):
            record = await self.lifecycle.store.get(run_id)
            if record.is_terminal or record.deadline_at is None:
                return record
            current = time.time() if now is None else now
            if current <= record.deadline_at or run_id in self._active_tokens:
                return record
            updated, _ = await self._fail_deadline(
                run_id,
                record.deadline_at,
                trace=trace,
            )
            return updated