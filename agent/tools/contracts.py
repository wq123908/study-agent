"""结构化工具结果契约：三态结果、错误分类、输出校验与任务结果映射。"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent.result import TaskError, TaskOutcome, TaskResult
from agent.run_state import RunPhase

def _ensure_json_value(
    value: Any,
    field_name: str,
) -> Any:
    """校验值可严格 JSON 编码（禁止 NaN/Infinity）并返回深拷贝隔离副本。"""
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 包含无法严格 JSON 编码的值: {exc}") from exc
    return json.loads(encoded)

class ToolResultStatus(str, Enum):
    """工具执行结果三态：把“结果未知”从普通失败中彻底分离出来。"""

    SUCCEEDED = "SUCCEEDED"  # 确定成功且通过输出契约校验
    FAILED = "FAILED"        # 确定失败（无未知副作用）
    UNKNOWN = "UNKNOWN"      # 状态未知（如写操作/同步线程超时），需对账核验

class ToolErrorCategory(str, Enum):
    """统一工具错误分类，为阶段 15 后续授权、脱敏、重试与防重提供标准口径。"""

    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENTS = "invalid_arguments"
    INVALID_OUTPUT = "invalid_output"
    UNAUTHORIZED = "unauthorized"
    DATA_POLICY_BLOCKED = "data_policy_blocked"
    BUDGET_EXCEEDED = "budget_exceeded"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    TRANSIENT = "transient"
    EXECUTION_ERROR = "execution_error"
    STATE_UNKNOWN = "state_unknown"

class ToolErrorDetail(BaseModel):
    """结构化工具错误：可直接映射为阶段 13 的 TaskError。"""

    model_config = ConfigDict(extra="forbid")

    category: ToolErrorCategory
    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator(
        "code",
        "message",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("错误字段不能为空")
        return cleaned

    @field_validator("details")
    @classmethod
    def _check_details(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("details 必须是字典对象")
        return _ensure_json_value(
            value,
            "details",
        )

    def to_task_error(self, *, tool_name: str) -> TaskError:
        """转换为阶段 13 的任务级结构化错误，保留工具来源与分类。"""
        return TaskError(
            code=self.code,
            message=self.message,
            source=f"tool:{tool_name}",
            retryable=self.retryable,
            details={
                "category": self.category.value,
                **copy.deepcopy(self.details),
            },
        )

class ToolOutputEnvelope(BaseModel):
    """工具可选的结构化返回信封：便于工具显式表达 FAILED 或 UNKNOWN 待核对状态。"""

    model_config = ConfigDict(extra="forbid")

    status: ToolResultStatus = ToolResultStatus.SUCCEEDED
    data: Any = None
    text: str | None = None
    error: ToolErrorDetail | None = None
    needs_verification: bool = False

    @field_validator("data")
    @classmethod
    def _check_data(cls, value: Any) -> Any:
        if value is None:
            return None
        return _ensure_json_value(
            value,
            "data",
        )

def validate_tool_output(
    raw_output: Any,
    *,
    output_model: type[BaseModel] | None = None,
) -> tuple[Any, str]:
    """校验工具返回值并生成 (结构化 data, 供模型阅读的文本 content)。"""
    if output_model is not None:
        if isinstance(raw_output, output_model):
            dumped = raw_output.model_dump(mode="json")
        elif isinstance(raw_output, dict):
            dumped = output_model.model_validate(raw_output).model_dump(mode="json")
        elif isinstance(raw_output, str):
            try:
                parsed = json.loads(raw_output)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"声明了输出契约 {output_model.__name__}，但返回了非 JSON 字符串"
                ) from exc
            if not isinstance(parsed, dict):
                raise ValueError(
                    f"声明了输出契约 {output_model.__name__}，JSON 根节点必须是对象"
                )
            dumped = output_model.model_validate(parsed).model_dump(mode="json")
        else:
            raise ValueError(
                f"返回类型 {type(raw_output).__name__} 无法匹配输出契约 {output_model.__name__}"
            )
        safe_data = _ensure_json_value(
            dumped,
            "tool_output",
        )
        return (
            safe_data,
            json.dumps(
                safe_data,
                ensure_ascii=False,
            ),
        )

    if isinstance(raw_output, BaseModel):
        safe_data = _ensure_json_value(
            raw_output.model_dump(mode="json"),
            "tool_output",
        )
        return (
            safe_data,
            json.dumps(
                safe_data,
                ensure_ascii=False,
            ),
        )
    if isinstance(raw_output, (dict, list)):
        safe_data = _ensure_json_value(
            raw_output,
            "tool_output",
        )
        return (
            safe_data,
            json.dumps(
                safe_data,
                ensure_ascii=False,
            ),
        )
    if isinstance(raw_output, float):
        safe_float = _ensure_json_value(
            raw_output,
            "tool_output",
        )
        return safe_float, str(safe_float)

    text = "" if raw_output is None else str(raw_output)
    data = (
        raw_output
        if isinstance(raw_output, (str, int, bool, type(None)))
        else text
    )
    return data, text

@dataclass
class ToolResult:
    """工具执行结果：完整保留 V1.0 字段，并扩展三态状态、结构化数据、错误分类与回执信息。"""

    tool_call_id: str
    name: str
    content: str
    ok: bool
    error_type: str | None = None
    duration_ms: float = 0.0
    status: ToolResultStatus | None = None
    data: Any = None
    error: ToolErrorDetail | None = None
    needs_verification: bool = False
    action_key: str | None = None
    replayed: bool = False
    supports_idempotency: bool | None = None

    def __post_init__(self) -> None:
        if self.status is None:
            if self.needs_verification:
                self.status = ToolResultStatus.UNKNOWN
            else:
                self.status = (
                    ToolResultStatus.SUCCEEDED
                    if self.ok
                    else ToolResultStatus.FAILED
                )
        elif not isinstance(self.status, ToolResultStatus):
            self.status = ToolResultStatus(self.status)

        if self.status is ToolResultStatus.UNKNOWN:
            self.needs_verification = True
            self.ok = False
        elif self.status is ToolResultStatus.FAILED:
            self.ok = False

    @property
    def is_unknown(self) -> bool:
        """结果状态未知或需要核对时返回 True。"""
        return self.status is ToolResultStatus.UNKNOWN or self.needs_verification

    def to_record(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "name": self.name,
            "ok": self.ok,
            "status": self.status.value if self.status else ToolResultStatus.FAILED.value,
            "content": self.content,
            "data": copy.deepcopy(self.data),
            "error_type": self.error_type,
            "error": self.error.model_dump(mode="json") if self.error else None,
            "needs_verification": self.needs_verification,
            "duration_ms": self.duration_ms,
            "action_key": self.action_key,
            "replayed": self.replayed,
            "supports_idempotency": self.supports_idempotency,
        }

    def to_task_result(
        self,
        run_id: str,
        *,
        run_phase: RunPhase = RunPhase.COMPLETED,
    ) -> TaskResult:
        """把单次工具结果映射为阶段 13 的 TaskResult，确保 UNKNOWN 准确回传为 NEEDS_VERIFICATION。"""
        if self.is_unknown:
            task_error = (
                self.error.to_task_error(tool_name=self.name)
                if self.error is not None
                else TaskError(
                    code=self.error_type or "state_unknown",
                    message=self.content or f"工具 {self.name} 执行状态未知，需核对",
                    source=f"tool:{self.name}",
                    retryable=False,
                )
            )
            return TaskResult(
                run_id=run_id,
                run_phase=run_phase,
                outcome=TaskOutcome.NEEDS_VERIFICATION,
                text=self.content or task_error.message,
                data={
                    "tool_call_id": self.tool_call_id,
                    "tool_name": self.name,
                    "tool_status": ToolResultStatus.UNKNOWN.value,
                },
                error=task_error,
            )

        if self.status is ToolResultStatus.SUCCEEDED:
            return TaskResult(
                run_id=run_id,
                run_phase=run_phase,
                outcome=TaskOutcome.SUCCEEDED,
                text=self.content or None,
                data={
                    "tool_call_id": self.tool_call_id,
                    "tool_name": self.name,
                    "output": copy.deepcopy(self.data),
                },
            )

        task_error = (
            self.error.to_task_error(tool_name=self.name)
            if self.error is not None
            else TaskError(
                code=self.error_type or "tool_failed",
                message=self.content or f"工具 {self.name} 执行失败",
                source=f"tool:{self.name}",
                retryable=False,
            )
        )
        return TaskResult(
            run_id=run_id,
            run_phase=run_phase,
            outcome=TaskOutcome.FAILED,
            text=self.content or None,
            data={
                "tool_call_id": self.tool_call_id,
                "tool_name": self.name,
                "tool_status": ToolResultStatus.FAILED.value,
            },
            error=task_error,
        )

def summarize_tool_results_for_task(
    run_id: str,
    results: list[ToolResult],
    *,
    final_text: str = "",
    run_phase: RunPhase = RunPhase.COMPLETED,
) -> TaskResult:
    """汇总一批工具执行结果回传给任务：只要存在 UNKNOWN 工具结果，任务绝不能报 SUCCEEDED。"""
    unknown_items = [r for r in results if r.is_unknown]
    failed_items = [r for r in results if r.status is ToolResultStatus.FAILED]
    succeeded_items = [r for r in results if r.status is ToolResultStatus.SUCCEEDED]

    if unknown_items:
        first = unknown_items[0]
        task_error = (
            first.error.to_task_error(tool_name=first.name)
            if first.error is not None
            else TaskError(
                code=first.error_type or "state_unknown",
                message=first.content or f"工具 {first.name} 执行状态未知，需核对",
                source=f"tool:{first.name}",
                retryable=False,
            )
        )
        return TaskResult(
            run_id=run_id,
            run_phase=run_phase,
            outcome=TaskOutcome.NEEDS_VERIFICATION,
            text=final_text or first.content or task_error.message,
            data={
                "unknown_tools": [r.name for r in unknown_items],
                "failed_tools": [r.name for r in failed_items],
                "succeeded_tools": [r.name for r in succeeded_items],
            },
            error=task_error,
        )

    if failed_items:
        first = failed_items[0]
        task_error = (
            first.error.to_task_error(tool_name=first.name)
            if first.error is not None
            else TaskError(
                code=first.error_type or "tool_failed",
                message=first.content or f"工具 {first.name} 执行失败",
                source=f"tool:{first.name}",
                retryable=False,
            )
        )
        outcome = TaskOutcome.PARTIAL if succeeded_items else TaskOutcome.FAILED
        return TaskResult(
            run_id=run_id,
            run_phase=run_phase,
            outcome=outcome,
            text=final_text or None,
            data={
                "failed_tools": [r.name for r in failed_items],
                "succeeded_tools": [r.name for r in succeeded_items],
            },
            error=task_error,
        )

    return TaskResult(
        run_id=run_id,
        run_phase=run_phase,
        outcome=TaskOutcome.SUCCEEDED,
        text=final_text or None,
        data={"succeeded_tools": [r.name for r in succeeded_items]},
    )