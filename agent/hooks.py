"""通用生命周期扩展点：支持任务/模型/工具/错误回调、跨 Agent 复用与 fail_open / fail_closed 容错。"""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


class HookStage(str, Enum):
    """Agent / Workflow 通用生命周期阶段。"""

    BEFORE_TASK = "before_task"
    AFTER_TASK = "after_task"
    BEFORE_MODEL = "before_model"
    AFTER_MODEL = "after_model"
    BEFORE_TOOL = "before_tool"
    AFTER_TOOL = "after_tool"
    ON_ERROR = "on_error"

class HookFailureMode(str, Enum):
    """Hook 回调自身抛错或超时时的处理策略（不影响显式 HookDecision.block）。"""

    FAIL_OPEN = "fail_open"
    FAIL_CLOSED = "fail_closed"


class HookAction(str, Enum):
    """Hook 回调的正常判定动作。"""

    CONTINUE = "continue"
    BLOCK = "block"

def _clean_name(
    value: Any,
    field_name: str,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必须是非空字符串")
    return value.strip()


def _clean_stages(
    stages: HookStage | Iterable[HookStage | str],
) -> frozenset[HookStage]:
    if isinstance(stages, HookStage):
        return frozenset({stages})
    if isinstance(stages, (str, bytes)):
        raise ValueError("stages 必须是 HookStage 或阶段集合，不能直接传裸字符串")
    cleaned: set[HookStage] = set()
    for item in stages:
        if isinstance(item, HookStage):
            cleaned.add(item)
        elif isinstance(item, str):
            cleaned.add(HookStage(item.strip()))
        else:
            raise ValueError(f"stages 包含无效阶段: {item!r}")
    if not cleaned:
        raise ValueError("stages 至少需要声明一个生命周期阶段")
    return frozenset(cleaned)


def _clean_agent_ids(
    items: Iterable[str] | None,
) -> frozenset[str]:
    if items is None:
        return frozenset()
    if isinstance(items, (str, bytes)):
        raise ValueError("agent_ids 必须是字符串集合或列表，不能直接传单个字符串")
    cleaned: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"agent_ids 包含无效元素: {item!r}")
        cleaned.add(item.strip())
    return frozenset(cleaned)


def _clean_timeout(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout 必须是大于 0 的数字或 None")
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        raise ValueError("timeout 必须是有限且大于 0 的秒数")
    return num

@dataclass(frozen=True)
class HookErrorRecord:
    """Hook 执行异常或被抑制阻断的审计记录。"""

    hook_name: str
    stage: str
    failure_mode: str
    error_type: str
    message: str
    duration_ms: float
    timestamp: float
    run_id: str | None = None
    agent_id: str | None = None

    def to_record(self) -> dict[str, Any]:
        return {
            "hook_name": self.hook_name,
            "stage": self.stage,
            "failure_mode": self.failure_mode,
            "error_type": self.error_type,
            "message": self.message,
            "duration_ms": round(self.duration_ms, 2),
            "timestamp": self.timestamp,
            "run_id": self.run_id,
            "agent_id": self.agent_id,
        }

@dataclass(frozen=True)
class HookInvocationRecord:
    """单次 Hook 调用的轻量追踪记录。"""

    hook_name: str
    stage: str
    status: str  # ok | blocked | error_ignored | error_raised
    duration_ms: float
    reason: str = ""

    def to_record(self) -> dict[str, Any]:
        return {
            "hook_name": self.hook_name,
            "stage": self.stage,
            "status": self.status,
            "duration_ms": round(self.duration_ms, 2),
            "reason": self.reason,
        }


class HookError(RuntimeError):
    """扩展点异常基类。"""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        hook_name: str = "",
        stage: str = "",
        details: dict[str, Any] | None = None,
        invocations: tuple[HookInvocationRecord, ...] = (),
        errors: tuple[HookErrorRecord, ...] = (),
    ) -> None:
        self.code = code
        self.hook_name = hook_name
        self.stage = stage
        self.details = dict(details or {})
        self.invocations = invocations
        self.errors = errors
        super().__init__(message)


class HookBlockedError(HookError):
    """策略 Hook 显式拒绝执行时抛出（不受 fail_open 吞掉）。"""

    def __init__(
        self,
        message: str,
        *,
        hook_name: str = "",
        stage: str = "",
        code: str = "hook_blocked",
        details: dict[str, Any] | None = None,
        invocations: tuple[HookInvocationRecord, ...] = (),
        errors: tuple[HookErrorRecord, ...] = (),
    ) -> None:
        super().__init__(
            message,
            code=code or "hook_blocked",
            hook_name=hook_name,
            stage=stage,
            details=details,
            invocations=invocations,
            errors=errors,
        )


class HookExecutionError(HookError):
    """fail_closed Hook 发生未捕获异常或超时时抛出。"""

    def __init__(
        self,
        message: str,
        *,
        hook_name: str,
        stage: str,
        cause_type: str,
        original: Exception | None = None,
        invocations: tuple[HookInvocationRecord, ...] = (),
        errors: tuple[HookErrorRecord, ...] = (),
    ) -> None:
        self.cause_type = cause_type
        self.original = original
        super().__init__(
            message,
            code="hook_error",
            hook_name=hook_name,
            stage=stage,
            details={"cause_type": cause_type},
            invocations=invocations,
            errors=errors,
        )

@dataclass
class HookContext:
    """传递给 Hook 回调的统一上下文。"""

    stage: HookStage
    run_id: str | None = None
    session_id: str | None = None
    user_id: str | None = None
    trace_id: str | None = None
    agent_id: str | None = None
    agent_version: str | None = None
    config_hash: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class HookDecision:
    """Hook 回调返回值；返回 None 等价于 HookDecision.allow()。"""

    action: HookAction = HookAction.CONTINUE
    reason: str = ""
    code: str = "hook_blocked"
    updates: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.action, HookAction):
            object.__setattr__(
                self,
                "action",
                HookAction(self.action),
            )
        if not isinstance(self.updates, dict):
            raise ValueError("HookDecision.updates 必须是字典")
        if not isinstance(self.metadata, dict):
            raise ValueError("HookDecision.metadata 必须是字典")
        object.__setattr__(
            self,
            "reason",
            (self.reason or "").strip(),
        )
        object.__setattr__(
            self,
            "code",
            (self.code or "hook_blocked").strip(),
        )
        object.__setattr__(
            self,
            "updates",
            dict(self.updates),
        )
        object.__setattr__(
            self,
            "metadata",
            dict(self.metadata),
        )

    @classmethod
    def allow(
        cls,
        *,
        updates: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> HookDecision:
        return cls(
            action=HookAction.CONTINUE,
            updates=updates or {},
            metadata=metadata or {},
        )

    @classmethod
    def block(
        cls,
        reason: str,
        *,
        code: str = "hook_blocked",
        metadata: dict[str, Any] | None = None,
    ) -> HookDecision:
        return cls(
            action=HookAction.BLOCK,
            reason=reason,
            code=code,
            metadata=metadata or {},
        )


@dataclass(frozen=True)
class HookEmitResult:
    """单次阶段触发后的汇总结果。"""

    stage: HookStage
    payload: dict[str, Any]
    metadata: dict[str, Any]
    invocations: tuple[HookInvocationRecord, ...] = ()
    errors: tuple[HookErrorRecord, ...] = ()


HookCallback = Callable[
    [HookContext],
    HookDecision | None | Awaitable[HookDecision | None],
]


@dataclass(frozen=True)
class ExtensionHook:
    """可跨 Agent 复用的单个 Hook 注册定义。"""

    name: str
    stages: frozenset[HookStage]
    callback: HookCallback
    failure_mode: HookFailureMode = HookFailureMode.FAIL_OPEN
    priority: int = 100
    timeout: float | None = None
    enabled: bool = True
    agent_ids: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "name",
            _clean_name(
                self.name,
                "hook.name",
            ),
        )
        object.__setattr__(
            self,
            "stages",
            _clean_stages(self.stages),
        )
        if not callable(self.callback):
            raise ValueError(f"hook '{self.name}' 的 callback 必须可调用")
        if not isinstance(self.failure_mode, HookFailureMode):
            object.__setattr__(
                self,
                "failure_mode",
                HookFailureMode(self.failure_mode),
            )
        if isinstance(self.priority, bool) or not isinstance(self.priority, int):
            raise ValueError("priority 必须是整数")
        object.__setattr__(
            self,
            "timeout",
            _clean_timeout(self.timeout),
        )
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled 必须是布尔值")
        object.__setattr__(
            self,
            "agent_ids",
            _clean_agent_ids(self.agent_ids),
        )

    def matches(
        self,
        stage: HookStage,
        agent_id: str | None,
    ) -> bool:
        if not self.enabled or stage not in self.stages:
            return False
        if self.agent_ids and agent_id not in self.agent_ids:
            return False
        return True

class BaseExtension:
    """多阶段类式扩展基类：子类只需覆写关心的生命周期方法。"""

    name: str = ""
    failure_mode: HookFailureMode = HookFailureMode.FAIL_OPEN
    priority: int = 100
    timeout: float | None = None
    enabled: bool = True
    agent_ids: frozenset[str] = frozenset()

    def before_task(self, ctx: HookContext) -> HookDecision | None | Awaitable[HookDecision | None]:
        return None

    def after_task(self, ctx: HookContext) -> HookDecision | None | Awaitable[HookDecision | None]:
        return None

    def before_model(self, ctx: HookContext) -> HookDecision | None | Awaitable[HookDecision | None]:
        return None

    def after_model(self, ctx: HookContext) -> HookDecision | None | Awaitable[HookDecision | None]:
        return None

    def before_tool(self, ctx: HookContext) -> HookDecision | None | Awaitable[HookDecision | None]:
        return None

    def after_tool(self, ctx: HookContext) -> HookDecision | None | Awaitable[HookDecision | None]:
        return None

    def on_error(self, ctx: HookContext) -> HookDecision | None | Awaitable[HookDecision | None]:
        return None

    def to_hooks(self) -> list[ExtensionHook]:
        ext_name = (getattr(self, "name", "") or "").strip() or type(self).__name__
        failure_mode = getattr(self, "failure_mode", HookFailureMode.FAIL_OPEN)
        priority = getattr(self, "priority", 100)
        timeout = getattr(self, "timeout", None)
        enabled = getattr(self, "enabled", True)
        agent_ids = getattr(self, "agent_ids", frozenset())
        hooks: list[ExtensionHook] = []
        cls = type(self)
        for stage in HookStage:
            method_name = stage.value
            cls_method = getattr(cls, method_name, None)
            base_method = getattr(BaseExtension, method_name)
            if cls_method is base_method:
                continue
            hooks.append(
                ExtensionHook(
                    name=f"{ext_name}.{method_name}",
                    stages=frozenset({stage}),
                    callback=getattr(self, method_name),
                    failure_mode=failure_mode,
                    priority=priority,
                    timeout=timeout,
                    enabled=enabled,
                    agent_ids=agent_ids,
                )
            )
        return hooks


@dataclass(frozen=True)
class _RegisteredHook:
    hook: ExtensionHook
    seq: int

class HookManager:
    """线程安全的生命周期扩展注册表与异步调度器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _RegisteredHook] = {}
        self._seq: int = 0

    def register(
        self,
        hook: ExtensionHook,
        *,
        replace: bool = False,
    ) -> ExtensionHook:
        if not isinstance(hook, ExtensionHook):
            raise TypeError(f"期望 ExtensionHook，实际收到: {type(hook).__name__}")
        with self._lock:
            if hook.name in self._entries and not replace:
                raise ValueError(f"Hook 名称 '{hook.name}' 已注册，如需覆盖请传 replace=True")
            seq = (
                self._entries[hook.name].seq
                if hook.name in self._entries
                else self._seq
            )
            if hook.name not in self._entries:
                self._seq += 1
            self._entries[hook.name] = _RegisteredHook(
                hook=hook,
                seq=seq,
            )
        return hook

    def register_extension(
        self,
        extension: BaseExtension,
        *,
        replace: bool = False,
    ) -> list[ExtensionHook]:
        if not isinstance(extension, BaseExtension):
            raise TypeError(f"期望 BaseExtension，实际收到: {type(extension).__name__}")
        hooks = extension.to_hooks()
        for hook in hooks:
            self.register(
                hook,
                replace=replace,
            )
        return hooks

    def on(
        self,
        stages: HookStage | Iterable[HookStage | str],
        callback: HookCallback,
        *,
        name: str | None = None,
        failure_mode: HookFailureMode = HookFailureMode.FAIL_OPEN,
        priority: int = 100,
        timeout: float | None = None,
        enabled: bool = True,
        agent_ids: Iterable[str] | None = None,
        replace: bool = False,
    ) -> ExtensionHook:
        resolved_name = name or getattr(callback, "__name__", "") or f"hook_{self._seq}"
        hook = ExtensionHook(
            name=resolved_name,
            stages=_clean_stages(stages),
            callback=callback,
            failure_mode=failure_mode,
            priority=priority,
            timeout=timeout,
            enabled=enabled,
            agent_ids=_clean_agent_ids(agent_ids),
        )
        return self.register(
            hook,
            replace=replace,
        )

    def unregister(self, name: str) -> bool:
        with self._lock:
            return self._entries.pop(name, None) is not None

    def has_hooks(
        self,
        stage: HookStage | None = None,
    ) -> bool:
        with self._lock:
            if stage is None:
                return any(entry.hook.enabled for entry in self._entries.values())
            return any(
                entry.hook.enabled and stage in entry.hook.stages
                for entry in self._entries.values()
            )

    def list_hooks(
        self,
        stage: HookStage | None = None,
    ) -> list[ExtensionHook]:
        with self._lock:
            entries = sorted(
                self._entries.values(),
                key=lambda item: (item.hook.priority, item.seq),
            )
        if stage is None:
            return [entry.hook for entry in entries]
        return [entry.hook for entry in entries if stage in entry.hook.stages]

    def clone(self) -> HookManager:
        """复制一份独立注册表，用于基于公共扩展为单个 Agent 追加专属 Hook。"""
        cloned = HookManager()
        with self._lock:
            cloned._entries = dict(self._entries)
            cloned._seq = self._seq
        return cloned

    async def emit(
        self,
        stage: HookStage,
        *,
        payload: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
        trace_id: str | None = None,
        agent_id: str | None = None,
        agent_version: str | None = None,
        config_hash: str | None = None,
        suppress_errors: bool = False,
    ) -> HookEmitResult:
        """按 (priority, seq) 升序依次执行匹配 Hook；返回合并后的 payload 与审计记录。"""
        working_payload = dict(payload or {})
        working_metadata = dict(metadata or {})
        with self._lock:
            matched = [
                entry.hook
                for entry in sorted(
                    self._entries.values(),
                    key=lambda item: (item.hook.priority, item.seq),
                )
                if entry.hook.matches(stage, agent_id)
            ]
        if not matched:
            return HookEmitResult(
                stage=stage,
                payload=working_payload,
                metadata=working_metadata,
            )

        ctx = HookContext(
            stage=stage,
            run_id=run_id,
            session_id=session_id,
            user_id=user_id,
            trace_id=trace_id,
            agent_id=agent_id,
            agent_version=agent_version,
            config_hash=config_hash,
            payload=working_payload,
            metadata=working_metadata,
        )
        invocations: list[HookInvocationRecord] = []
        errors: list[HookErrorRecord] = []

        for hook in matched:
            start = time.perf_counter()
            decision: HookDecision | None = None
            try:
                raw = hook.callback(ctx)
                if inspect.isawaitable(raw):
                    if hook.timeout is not None:
                        raw = await asyncio.wait_for(
                            raw,
                            timeout=hook.timeout,
                        )
                    else:
                        raw = await raw
                if raw is None:
                    decision = HookDecision.allow()
                elif isinstance(raw, HookDecision):
                    decision = raw
                else:
                    raise TypeError(
                        f"Hook '{hook.name}' 必须返回 HookDecision 或 None，"
                        f"实际返回 {type(raw).__name__}"
                    )
            except HookBlockedError as exc:
                duration_ms = (time.perf_counter() - start) * 1000
                reason = str(exc) or f"扩展 '{hook.name}' 阻断了阶段 {stage.value}"
                invocations.append(
                    HookInvocationRecord(
                        hook_name=hook.name,
                        stage=stage.value,
                        status="blocked",
                        duration_ms=duration_ms,
                        reason=reason,
                    )
                )
                if suppress_errors:
                    errors.append(
                        HookErrorRecord(
                            hook_name=hook.name,
                            stage=stage.value,
                            failure_mode=hook.failure_mode.value,
                            error_type="HookBlockedError",
                            message=reason,
                            duration_ms=duration_ms,
                            timestamp=time.time(),
                            run_id=run_id,
                            agent_id=agent_id,
                        )
                    )
                    logger.warning(
                        "Hook '%s' 在阶段 %s 发起阻断（已抑制）: %s",
                        hook.name,
                        stage.value,
                        reason,
                    )
                    continue
                raise HookBlockedError(
                    reason,
                    hook_name=exc.hook_name or hook.name,
                    stage=exc.stage or stage.value,
                    code=exc.code,
                    details=exc.details,
                    invocations=tuple(invocations),
                    errors=tuple(errors),
                ) from exc
            except Exception as exc:
                duration_ms = (time.perf_counter() - start) * 1000
                cause_type = type(exc).__name__
                err_msg = str(exc) or cause_type
                errors.append(
                    HookErrorRecord(
                        hook_name=hook.name,
                        stage=stage.value,
                        failure_mode=hook.failure_mode.value,
                        error_type=cause_type,
                        message=err_msg,
                        duration_ms=duration_ms,
                        timestamp=time.time(),
                        run_id=run_id,
                        agent_id=agent_id,
                    )
                )
                if suppress_errors or hook.failure_mode is HookFailureMode.FAIL_OPEN:
                    invocations.append(
                        HookInvocationRecord(
                            hook_name=hook.name,
                            stage=stage.value,
                            status="error_ignored",
                            duration_ms=duration_ms,
                            reason=err_msg,
                        )
                    )
                    logger.warning(
                        "Hook '%s' 在阶段 %s 执行异常（%s，已忽略）: %s: %s",
                        hook.name,
                        stage.value,
                        "suppressed" if suppress_errors else hook.failure_mode.value,
                        cause_type,
                        err_msg,
                    )
                    continue
                invocations.append(
                    HookInvocationRecord(
                        hook_name=hook.name,
                        stage=stage.value,
                        status="error_raised",
                        duration_ms=duration_ms,
                        reason=err_msg,
                    )
                )
                logger.error(
                    "Hook '%s' 在阶段 %s 执行异常（fail_closed，中止执行）: %s: %s",
                    hook.name,
                    stage.value,
                    cause_type,
                    err_msg,
                )
                raise HookExecutionError(
                    f"扩展 '{hook.name}' 在阶段 {stage.value} 执行失败: {cause_type}: {err_msg}",
                    hook_name=hook.name,
                    stage=stage.value,
                    cause_type=cause_type,
                    original=exc,
                    invocations=tuple(invocations),
                    errors=tuple(errors),
                ) from exc

            duration_ms = (time.perf_counter() - start) * 1000
            if decision.action is HookAction.BLOCK:
                reason = decision.reason or f"扩展 '{hook.name}' 阻断了阶段 {stage.value}"
                invocations.append(
                    HookInvocationRecord(
                        hook_name=hook.name,
                        stage=stage.value,
                        status="blocked",
                        duration_ms=duration_ms,
                        reason=reason,
                    )
                )
                if suppress_errors:
                    errors.append(
                        HookErrorRecord(
                            hook_name=hook.name,
                            stage=stage.value,
                            failure_mode=hook.failure_mode.value,
                            error_type="HookBlockedError",
                            message=reason,
                            duration_ms=duration_ms,
                            timestamp=time.time(),
                            run_id=run_id,
                            agent_id=agent_id,
                        )
                    )
                    logger.warning(
                        "Hook '%s' 在阶段 %s 返回阻断（已抑制）: %s",
                        hook.name,
                        stage.value,
                        reason,
                    )
                    continue
                raise HookBlockedError(
                    reason,
                    hook_name=hook.name,
                    stage=stage.value,
                    code=decision.code,
                    details=decision.metadata,
                    invocations=tuple(invocations),
                    errors=tuple(errors),
                )

            if decision.updates:
                ctx.payload.update(decision.updates)
            if decision.metadata:
                ctx.metadata.update(decision.metadata)
            invocations.append(
                HookInvocationRecord(
                    hook_name=hook.name,
                    stage=stage.value,
                    status="ok",
                    duration_ms=duration_ms,
                )
            )

        return HookEmitResult(
            stage=stage,
            payload=ctx.payload,
            metadata=ctx.metadata,
            invocations=tuple(invocations),
            errors=tuple(errors),
        )

def coerce_hook_manager(
    hooks: HookManager | Iterable[ExtensionHook | BaseExtension] | None,
) -> HookManager:
    """将 None / HookManager / Hook 或 Extension 可迭代对象统一规范为 HookManager。"""
    if hooks is None:
        return HookManager()
    if isinstance(hooks, HookManager):
        return hooks
    if isinstance(hooks, (str, bytes)):
        raise TypeError("hooks 不能是字符串或字节串")
    manager = HookManager()
    for item in hooks:
        if isinstance(item, ExtensionHook):
            manager.register(item)
        elif isinstance(item, BaseExtension):
            manager.register_extension(item)
        else:
            raise TypeError(
                f"hooks 元素必须是 ExtensionHook 或 BaseExtension，实际收到: {type(item).__name__}"
            )
    return manager
__all__ = [
    "BaseExtension",
    "ExtensionHook",
    "HookAction",
    "HookBlockedError",
    "HookCallback",
    "HookContext",
    "HookDecision",
    "HookEmitResult",
    "HookError",
    "HookErrorRecord",
    "HookExecutionError",
    "HookFailureMode",
    "HookInvocationRecord",
    "HookManager",
    "HookStage",
    "coerce_hook_manager",
]