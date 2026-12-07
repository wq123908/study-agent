"""执行策略：只读工具重试、可中断退避、运行截止收紧与 Token/调用次数预算。"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agent.run_control import (
    CancellationToken,
    RunDeadlineExceededError,
)

if TYPE_CHECKING:
    from agent.tools.base import RiskLevel

class TransientToolError(RuntimeError):
    """可重试的临时工具故障（如上游限流 429、服务抖动 503 或短暂断连）。"""


class BudgetExceededError(RuntimeError):
    """运行超出 Token、工具调用或模型调用预算上限时抛出。"""

    def __init__(
        self,
        *,
        dimension: str,
        limit: int,
        used: int,
    ) -> None:
        self.dimension = dimension
        self.limit = limit
        self.used = used
        self.code = "budget_exceeded"
        super().__init__(
            f"运行超出预算上限({dimension}): 已用 {used} / 上限 {limit}"
        )

class LoopTrippedError(RuntimeError):
    """重复无效工具调用触发 LoopGuard 熔断且策略要求失败终结时抛出。"""

    def __init__(
        self,
        violations: int,
        max_violations: int,
    ) -> None:
        self.violations = violations
        self.max_violations = max_violations
        self.code = "loop_guard_tripped"
        super().__init__(
            f"重复无效工具调用触发熔断（累计违规 {violations} / 上限 {max_violations}）"
        )

TRANSIENT_TOOL_EXCEPTIONS = (
    TransientToolError,
    asyncio.TimeoutError,
    TimeoutError,
    ConnectionError,
)

def is_transient_exception(exc: BaseException) -> bool:
    """判断异常是否属于可有限重试的临时故障。"""
    return isinstance(
        exc,
        TRANSIENT_TOOL_EXCEPTIONS,
    )

def _validate_positive_limit(
    value: int | None,
    name: str,
) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须是 >= 1 的整数或 None，当前值: {value!r}")

@dataclass(frozen=True)
class RetryPolicy:
    """工具重试与超时收紧策略（默认 max_retries=0，严禁重试副作用工具）。"""

    max_retries: int = 0
    base_delay: float = 0.05
    max_delay: float = 1.0
    read_only_only: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int) or self.max_retries < 0:
            raise ValueError(f"max_retries 必须是 >= 0 的整数: {self.max_retries!r}")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("退避延迟不能为负数")

    def should_retry(
        self,
        risk_level: RiskLevel,
        attempt: int,
        retryable_error: bool,
    ) -> bool:
        """attempt 从 1 开始计数；返回是否允许继续下一次重试。"""
        if not retryable_error:
            return False
        if self.read_only_only:
            from agent.tools.base import RiskLevel

            if risk_level is not RiskLevel.READ_ONLY:
                return False
        return attempt <= self.max_retries

    def backoff_seconds(self, attempt: int) -> float:
        """指数退避计算（attempt=1 -> base_delay, 2 -> 2*base_delay ...）。"""
        if self.base_delay <= 0 or self.max_delay <= 0:
            return 0.0
        return min(
            self.max_delay,
            self.base_delay * (2 ** max(0, attempt - 1)),
        )

    def effective_timeout(
        self,
        tool_timeout: float,
        token: CancellationToken | None = None,
        *,
        now: float | None = None,
    ) -> float:
        """联动运行截止时间收紧单次工具超时；已取消或已超期立刻抛错。"""
        if token is None:
            return tool_timeout
        token.check(now=now)
        remaining = token.remaining_seconds(now=now)
        if remaining is None:
            return tool_timeout
        if remaining <= 0.0:
            assert token.deadline_at is not None
            raise RunDeadlineExceededError(
                token.run_id,
                token.deadline_at,
            )
        return min(
            tool_timeout,
            remaining,
        )

async def sleep_with_cancel(
    seconds: float,
    token: CancellationToken | None = None,
) -> None:
    """可响应取消信号与截止时间的退避休眠（取消时毫秒级打断）。"""
    if token is not None:
        token.check()
    if seconds <= 0:
        return
    if token is None:
        await asyncio.sleep(seconds)
        return
    remaining = token.remaining_seconds()
    wait_time = (
        seconds
        if remaining is None
        else min(
            seconds,
            remaining,
        )
    )
    if wait_time <= 0:
        token.check()
        return
    try:
        await asyncio.wait_for(
            token.wait_cancelled(),
            timeout=wait_time,
        )
    except asyncio.TimeoutError:
        token.check()
        if (
            remaining is not None
            and seconds > remaining
            and token.deadline_at is not None
            and time.time() >= token.deadline_at
        ):
            raise RunDeadlineExceededError(
                token.run_id,
                token.deadline_at,
            ) from None
        return
    token.check()

@dataclass(frozen=True)
class RunBudget:
    """单次运行的资源预算与死循环终态配置（全 None 表示不限制，兼容 V1.0）。"""

    max_total_tokens: int | None = None
    max_tool_calls: int | None = None
    max_llm_calls: int | None = None
    fail_on_loop_trip: bool = False

    def __post_init__(self) -> None:
        _validate_positive_limit(
            self.max_total_tokens,
            "max_total_tokens",
        )
        _validate_positive_limit(
            self.max_tool_calls,
            "max_tool_calls",
        )
        _validate_positive_limit(
            self.max_llm_calls,
            "max_llm_calls",
        )


class BudgetTracker:
    """单次运行期实时预算记账本。"""

    def __init__(self, budget: RunBudget | None = None) -> None:
        self.budget = budget or RunBudget()
        self.tokens_used: int = 0
        self.tool_calls_used: int = 0
        self.llm_calls_used: int = 0

    def consume_llm_call(self) -> None:
        limit = self.budget.max_llm_calls
        if limit is not None and self.llm_calls_used + 1 > limit:
            raise BudgetExceededError(
                dimension="llm_calls",
                limit=limit,
                used=self.llm_calls_used + 1,
            )
        self.llm_calls_used += 1

    def consume_tool_call(self, count: int = 1) -> None:
        limit = self.budget.max_tool_calls
        if limit is not None and self.tool_calls_used + count > limit:
            raise BudgetExceededError(
                dimension="tool_calls",
                limit=limit,
                used=self.tool_calls_used + count,
            )
        self.tool_calls_used += count

    def add_usage(self, usage: dict[str, Any] | None) -> None:
        if not usage:
            return
        total = usage.get("total_tokens")
        if isinstance(total, (int, float)) and not isinstance(total, bool):
            delta = int(total)
        else:
            prompt = usage.get("prompt_tokens") or 0
            completion = usage.get("completion_tokens") or 0
            delta = int(prompt) + int(completion)
        if delta > 0:
            self.tokens_used += delta
        limit = self.budget.max_total_tokens
        if limit is not None and self.tokens_used > limit:
            raise BudgetExceededError(
                dimension="tokens",
                limit=limit,
                used=self.tokens_used,
            )

    def snapshot(self) -> dict[str, Any]:
        return {
            "tokens_used": self.tokens_used,
            "tool_calls_used": self.tool_calls_used,
            "llm_calls_used": self.llm_calls_used,
            "max_total_tokens": self.budget.max_total_tokens,
            "max_tool_calls": self.budget.max_tool_calls,
            "max_llm_calls": self.budget.max_llm_calls,
        }