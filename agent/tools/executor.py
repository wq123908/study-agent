"""工具执行器：参数校验、并发限流、超时熔断、输出契约校验与错误分类。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Callable

from pydantic import ValidationError

from agent.data_policy import (
    AllowAllDataPolicy,
    DataEgressPolicy,
    DataPurpose,
    EgressContext,
)
from agent.execution_policy import (
    RetryPolicy,
    is_transient_exception,
    sleep_with_cancel,
)
from agent.message import ToolCallItem
from agent.observability.tracer import span
from agent.run_control import (
    CancellationToken,
    RunCancelledError,
    RunDeadlineExceededError,
)
from agent.tools.base import RiskLevel, ToolContext, ToolRegistry, ToolSpec
from agent.tools.contracts import (
    ToolErrorCategory,
    ToolErrorDetail,
    ToolOutputEnvelope,
    ToolResult,
    ToolResultStatus,
    validate_tool_output,
)
from agent.tools.policy import (
    AllowAllToolPolicy,
    AuthorizationDecision,
    ToolPolicy,
)

logger = logging.getLogger(__name__)
FaultInjector = Callable[[str], BaseException | None]  # 故障注入钩子（供混沌评测使用）

async def _await_with_cancel(
    coro: Any,
    timeout: float,
    token: CancellationToken | None,
) -> Any:
    """在超时与取消令牌双重约束下等待单次工具执行完成。"""
    if token is None:
        return await asyncio.wait_for(
            coro,
            timeout=timeout,
        )
    token.check()
    run_task = asyncio.create_task(coro)
    cancel_task = asyncio.create_task(token.wait_cancelled())
    try:
        done, _ = await asyncio.wait(
            {run_task, cancel_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done:
            run_task.cancel()
            try:
                await run_task
            except (asyncio.CancelledError, Exception):
                pass
            token.check()
        if run_task in done:
            return run_task.result()
        run_task.cancel()
        try:
            await run_task
        except (asyncio.CancelledError, Exception):
            pass
        raise asyncio.TimeoutError()
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
            try:
                await cancel_task
            except asyncio.CancelledError:
                pass

class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        default_timeout: float = 15.0,
        max_concurrency: int = 5,
        max_output_chars: int = 4000,
        fault_injector: FaultInjector | None = None,
        policy: ToolPolicy | None = None,
        data_policy: DataEgressPolicy | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self.registry = registry
        self.default_timeout = default_timeout
        self.max_output_chars = max_output_chars
        self.fault_injector = fault_injector
        self.policy: ToolPolicy = policy or AllowAllToolPolicy()
        self.data_policy: DataEgressPolicy = data_policy or AllowAllDataPolicy()
        self.retry_policy: RetryPolicy = retry_policy or RetryPolicy()
        self._semaphore = asyncio.Semaphore(max_concurrency)  # 限制同时执行的工具总数

    def authorize(
        self,
        name: str,
        ctx: ToolContext | None = None,
    ) -> AuthorizationDecision:
        """对单个工具执行统一权限判定（供引擎与执行入口共用）。"""
        spec = self.registry.get(name)
        if spec is None:
            return AuthorizationDecision(
                allowed=False,
                code="unknown_tool",
                reason=f"未注册工具 '{name}'",
            )
        return self.policy.authorize(
            spec,
            ctx or ToolContext(),
        )

    def visible_tool_names(
        self,
        ctx: ToolContext | None = None,
        *,
        allowed: set[str] | None = None,
    ) -> list[str]:
        """返回当前上下文可见且获授权的工具名称列表。"""
        effective_ctx = ctx or ToolContext()
        visible: list[str] = []
        for name in self.registry.names():
            if allowed is not None and name not in allowed:
                continue
            spec = self.registry.get(name)
            if spec is not None and self.policy.authorize(spec, effective_ctx).allowed:
                visible.append(name)
        return visible

    def openai_schemas(
        self,
        allowed: set[str] | None = None,
        *,
        ctx: ToolContext | None = None,
    ) -> list[dict[str, Any]]:
        visible = set(
            self.visible_tool_names(
                ctx=ctx,
                allowed=allowed,
            )
        )
        return self.registry.openai_schemas(visible)

    def risk_of(self, name: str) -> RiskLevel | None:
        spec = self.registry.get(name)
        return spec.risk_level if spec else None

    def is_high_risk(self, name: str) -> bool:
        return self.risk_of(name) == RiskLevel.HIGH_RISK

    def _truncate(self, text: str) -> str:
        if len(text) <= self.max_output_chars:
            return text
        omitted = len(text) - self.max_output_chars
        return text[: self.max_output_chars] + f"\n[输出过长，已截断 {omitted} 个字符]"

    def _handle_output(
        self,
        spec: ToolSpec,
        output: Any,
        finish: Callable[..., ToolResult],
    ) -> ToolResult:
        """统一校验工具输出（兼容普通返回值与显式 ToolOutputEnvelope）。"""
        if isinstance(output, ToolOutputEnvelope):
            if output.status is ToolResultStatus.UNKNOWN or output.needs_verification:
                err = output.error or ToolErrorDetail(
                    category=ToolErrorCategory.STATE_UNKNOWN,
                    code="state_unknown",
                    message=output.text or f"工具 '{spec.name}' 返回未知执行状态，需核对",
                    retryable=False,
                )
                return finish(
                    content=output.text or f"[工具状态未知] {err.message}",
                    ok=False,
                    error_type=err.code,
                    status=ToolResultStatus.UNKNOWN,
                    data=output.data,
                    error=err,
                    needs_verification=True,
                )
            if output.status is ToolResultStatus.FAILED:
                err = output.error or ToolErrorDetail(
                    category=ToolErrorCategory.EXECUTION_ERROR,
                    code="tool_failed",
                    message=output.text or f"工具 '{spec.name}' 报告执行失败",
                    retryable=False,
                )
                return finish(
                    content=output.text or f"[工具执行失败] {err.message}",
                    ok=False,
                    error_type=err.code,
                    status=ToolResultStatus.FAILED,
                    data=output.data,
                    error=err,
                )
            try:
                data, formatted = validate_tool_output(
                    output.data,
                    output_model=spec.output_model,
                )
            except (ValidationError, ValueError, TypeError) as exc:
                err = ToolErrorDetail(
                    category=ToolErrorCategory.INVALID_OUTPUT,
                    code="invalid_output",
                    message=f"工具 '{spec.name}' 输出不符合契约: {exc}",
                    retryable=False,
                )
                return finish(
                    content=f"[输出校验失败] {err.message}",
                    ok=False,
                    error_type="invalid_output",
                    status=ToolResultStatus.FAILED,
                    error=err,
                )
            return finish(
                content=output.text if output.text is not None else formatted,
                ok=True,
                status=ToolResultStatus.SUCCEEDED,
                data=data,
            )

        try:
            data, formatted = validate_tool_output(
                output,
                output_model=spec.output_model,
            )
        except (ValidationError, ValueError, TypeError) as exc:
            err = ToolErrorDetail(
                category=ToolErrorCategory.INVALID_OUTPUT,
                code="invalid_output",
                message=f"工具 '{spec.name}' 输出不符合契约: {exc}",
                retryable=False,
            )
            return finish(
                content=f"[输出校验失败] {err.message}",
                ok=False,
                error_type="invalid_output",
                status=ToolResultStatus.FAILED,
                error=err,
            )
        return finish(
            content=formatted,
            ok=True,
            status=ToolResultStatus.SUCCEEDED,
            data=data,
        )


    async def _run(
        self,
        spec: ToolSpec,
        call: ToolCallItem,
        ctx: ToolContext | None,
        finish: Callable[..., ToolResult],
        *,
        token: CancellationToken | None = None,
    ) -> ToolResult:
        try:
            raw_args = json.loads(call.arguments or "{}")
            if not isinstance(raw_args, dict):
                raise ValueError("参数必须是 JSON 对象")
            validated = spec.args_model(**raw_args).model_dump()
        except (json.JSONDecodeError, ValueError, ValidationError, TypeError) as exc:
            err = ToolErrorDetail(
                category=ToolErrorCategory.INVALID_ARGUMENTS,
                code="invalid_arguments",
                message=f"工具 '{spec.name}' 入参有误: {exc}",
                retryable=False,
            )
            return finish(
                content=f"[参数校验失败] 工具 '{spec.name}' 入参有误: {exc}。请对照参数 Schema 修正后重试。",
                ok=False,
                error_type="invalid_arguments",
                status=ToolResultStatus.FAILED,
                error=err,
            )

        effective_ctx = ctx or ToolContext()
        egress = self.data_policy.inspect(
            validated,
            EgressContext(
                recipient=f"tool:{spec.name}",
                purpose=DataPurpose.TOOL_CALL,
                tenant_id=effective_ctx.tenant_id,
                user_id=effective_ctx.user_id,
            ),
        )
        if not egress.allowed:
            err = ToolErrorDetail(
                category=ToolErrorCategory.DATA_POLICY_BLOCKED,
                code="data_policy_blocked",
                message=egress.blocked_reason or f"工具 '{spec.name}' 参数被数据发送策略拦截",
                retryable=False,
                details={"matched_fields": egress.redacted_fields},
            )
            return finish(
                content=f"[数据策略拦截] 工具 '{spec.name}' 外发参数被拒绝: {err.message}",
                ok=False,
                error_type="data_policy_blocked",
                status=ToolResultStatus.FAILED,
                error=err,
            )
        validated = egress.payload

        if spec.context_param:
            validated[spec.context_param] = effective_ctx

        base_timeout = spec.timeout or self.default_timeout
        attempt = 1
        while True:
            attempt_timeout = self.retry_policy.effective_timeout(
                base_timeout,
                token,
            )
            retry_delay: float | None = None
            async with self._semaphore:
                try:
                    if (
                        self.fault_injector
                        and (fault := self.fault_injector(spec.name)) is not None
                    ):
                        raise fault
                    if spec.is_async:
                        coro = spec.func(**validated)
                    else:
                        coro = asyncio.to_thread(
                            spec.func,
                            **validated,
                        )
                    output = await _await_with_cancel(
                        coro,
                        attempt_timeout,
                        token,
                    )
                    return self._handle_output(
                        spec=spec,
                        output=output,
                        finish=finish,
                    )
                except (RunCancelledError, RunDeadlineExceededError):
                    raise
                except (asyncio.TimeoutError, TimeoutError):
                    if spec.risk_level in (RiskLevel.WRITE, RiskLevel.HIGH_RISK):
                        sync_thread = not spec.is_async
                        err = ToolErrorDetail(
                            category=ToolErrorCategory.STATE_UNKNOWN,
                            code="timeout_state_unknown",
                            message=(
                                f"副作用工具 '{spec.name}' 超过 {attempt_timeout}s 未响应，"
                                "后台执行状态未知，需核对后再决定后续动作"
                            ),
                            retryable=False,
                            details={
                                "timeout_seconds": attempt_timeout,
                                "risk_level": spec.risk_level.value,
                                "sync_thread": sync_thread,
                                "attempts": attempt,
                            },
                        )
                        return finish(
                            content=(
                                f"[工具执行超时·状态未知] 副作用工具 '{spec.name}' 超过 {attempt_timeout}s 未响应，"
                                "后台可能已完成写入，禁止盲目重试，请进行结果核对。"
                            ),
                            ok=False,
                            error_type="timeout",
                            status=ToolResultStatus.UNKNOWN,
                            error=err,
                            needs_verification=True,
                        )
                    if token is not None:
                        token.check()
                    if self.retry_policy.should_retry(
                        spec.risk_level,
                        attempt,
                        True,
                    ):
                        retry_delay = self.retry_policy.backoff_seconds(attempt)
                        logger.warning(
                            "工具 %s 第 %d 次超时(%.2fs)，%.3fs 后重试",
                            spec.name,
                            attempt,
                            attempt_timeout,
                            retry_delay,
                        )
                    else:
                        err = ToolErrorDetail(
                            category=ToolErrorCategory.TIMEOUT,
                            code="timeout",
                            message=f"只读工具 '{spec.name}' 超过 {attempt_timeout}s 未响应",
                            retryable=True,
                            details={
                                "timeout_seconds": attempt_timeout,
                                "attempts": attempt,
                            },
                        )
                        return finish(
                            content=f"[工具执行超时] 工具 '{spec.name}' 超过 {attempt_timeout}s 未响应，可稍后重试或换用其他方式。",
                            ok=False,
                            error_type="timeout",
                            status=ToolResultStatus.FAILED,
                            error=err,
                        )
                except Exception as exc:
                    if is_transient_exception(exc):
                        if token is not None:
                            token.check()
                        if self.retry_policy.should_retry(
                            spec.risk_level,
                            attempt,
                            True,
                        ):
                            retry_delay = self.retry_policy.backoff_seconds(attempt)
                            logger.warning(
                                "工具 %s 第 %d 次遇临时故障 %s，%.3fs 后重试",
                                spec.name,
                                attempt,
                                type(exc).__name__,
                                retry_delay,
                            )
                        else:
                            err = ToolErrorDetail(
                                category=ToolErrorCategory.TRANSIENT,
                                code="transient_error",
                                message=f"{type(exc).__name__}: {exc}",
                                retryable=spec.risk_level is RiskLevel.READ_ONLY,
                                details={
                                    "exception_type": type(exc).__name__,
                                    "attempts": attempt,
                                },
                            )
                            return finish(
                                content=f"[临时工具故障] 工具 '{spec.name}' 暂时不可用: {type(exc).__name__}: {exc}",
                                ok=False,
                                error_type="transient_error",
                                status=ToolResultStatus.FAILED,
                                error=err,
                            )
                    else:
                        logger.exception("工具 %s 运行异常", spec.name)
                        err = ToolErrorDetail(
                            category=ToolErrorCategory.EXECUTION_ERROR,
                            code="exception",
                            message=f"{type(exc).__name__}: {exc}",
                            retryable=False,
                            details={
                                "exception_type": type(exc).__name__,
                                "attempts": attempt,
                            },
                        )
                        return finish(
                            content=f"[工具运行异常] 工具 '{spec.name}' 内部报错: {type(exc).__name__}: {exc}",
                            ok=False,
                            error_type="exception",
                            status=ToolResultStatus.FAILED,
                            error=err,
                        )

            if retry_delay is not None:
                await sleep_with_cancel(
                    retry_delay,
                    token,
                )
                attempt += 1

    async def execute_one(
        self,
        call: ToolCallItem,
        ctx: ToolContext | None = None,
        *,
        token: CancellationToken | None = None,
    ) -> ToolResult:
        started = time.perf_counter()

        def finish(
            content: str,
            ok: bool,
            error_type: str | None = None,
            *,
            status: ToolResultStatus | None = None,
            data: Any = None,
            error: ToolErrorDetail | None = None,
            needs_verification: bool = False,
        ) -> ToolResult:
            return ToolResult(
                tool_call_id=call.id,
                name=call.name,
                content=self._truncate(content),
                ok=ok,
                error_type=error_type,
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
                status=status,
                data=data,
                error=error,
                needs_verification=needs_verification,
            )

        with span(
            kind="tool",
            name=call.name,
            input={"arguments": call.arguments},
        ) as sp:
            if token is not None:
                token.check()
            spec = self.registry.get(call.name)
            if spec is None:
                err = ToolErrorDetail(
                    category=ToolErrorCategory.UNKNOWN_TOOL,
                    code="unknown_tool",
                    message=f"未注册工具 '{call.name}'",
                    retryable=False,
                )
                result = finish(
                    content=f"[工具不存在] 未注册工具 '{call.name}'，可用工具: {', '.join(self.registry.names())}。",
                    ok=False,
                    error_type="unknown_tool",
                    status=ToolResultStatus.FAILED,
                    error=err,
                )
            else:
                effective_ctx = ctx or ToolContext()
                decision = self.policy.authorize(
                    spec,
                    effective_ctx,
                )
                if not decision.allowed:
                    err = ToolErrorDetail(
                        category=ToolErrorCategory.UNAUTHORIZED,
                        code=decision.code or "unauthorized",
                        message=decision.reason or f"无权执行工具 '{spec.name}'",
                        retryable=False,
                        details={
                            "user_id": effective_ctx.user_id,
                            "tenant_id": effective_ctx.tenant_id,
                            "invocation_source": effective_ctx.invocation_source,
                        },
                    )
                    result = finish(
                        content=f"[权限拒绝] 工具 '{spec.name}' 未获授权: {err.message}",
                        ok=False,
                        error_type="unauthorized",
                        status=ToolResultStatus.FAILED,
                        error=err,
                    )
                else:
                    result = await self._run(
                        spec=spec,
                        call=call,
                        ctx=effective_ctx,
                        finish=finish,
                        token=token,
                    )
            sp.update(
                output=result.content[:500],
                ok=result.ok,
                status=result.status.value if result.status else None,
                error_type=result.error_type,
                needs_verification=result.needs_verification,
            )
            if not result.ok:
                sp.set_error(result.error_type or "error")
        logger.info(
            "工具 %s 完成 status=%s ok=%s 耗时=%.1fms",
            call.name,
            result.status.value if result.status else "UNKNOWN",
            result.ok,
            result.duration_ms,
        )
        return result

    async def execute_batch(
        self,
        calls: list[ToolCallItem],
        ctx: ToolContext | None = None,
        *,
        token: CancellationToken | None = None,
    ) -> list[ToolResult]:
        """并发执行同一步内的多个工具调用，结果顺序与输入一致。"""
        coros = [
            self.execute_one(
                call=c,
                ctx=ctx,
                token=token,
            )
            for c in calls
        ]
        return list(await asyncio.gather(*coros))