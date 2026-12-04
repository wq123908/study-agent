
"""通用挂起与唤醒：统一承载审批（复用 HITL）、补输入与外部异步信号。"""
from __future__ import annotations

import copy
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from agent.engine.events import AgentEvent
from agent.observability.tracer import Trace
from agent.run_lifecycle import RunLifecycle
from agent.run_state import RunPhase, RunRecord
from agent.state import PendingApproval

def _new_wait_id() -> str:
    """生成带前缀的唯一等待标识，防止旧唤醒请求误触发新等待。"""
    return f"wait_{uuid.uuid4().hex[:16]}"


def _ensure_json_dict(
    value: Any,
    field_name: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} 必须是字典对象")
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 包含无法 JSON 编码的值: {exc}") from exc
    return json.loads(encoded)

class WaitKind(str, Enum):
    """通用挂起类型：覆盖人工审批、用户补输入与外部异步回调。"""

    APPROVAL = "APPROVAL"
    USER_INPUT = "USER_INPUT"
    EXTERNAL_SIGNAL = "EXTERNAL_SIGNAL"

class WaitMismatchError(ValueError):
    """唤醒请求与当前等待记录不匹配（状态不对、ID/类型错或续跑参数不合法）时抛出。"""

@dataclass
class WaitRecord:
    """统一等待记录：随 RunRecord 原子持久化，重启后仍可精准核对唤醒请求。"""

    kind: WaitKind
    prompt: str
    payload: dict[str, Any] = field(default_factory=dict)
    wait_id: str = field(default_factory=_new_wait_id)
    created_at: float = field(default_factory=time.time)
    expires_at: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, WaitKind):
            try:
                self.kind = WaitKind(self.kind)
            except ValueError as exc:
                raise ValueError(f"无效的等待类型: {self.kind!r}") from exc
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError("等待说明 prompt 不能为空")
        self.prompt = self.prompt.strip()
        if not isinstance(self.wait_id, str) or not self.wait_id.strip():
            raise ValueError("wait_id 不能为空")
        self.wait_id = self.wait_id.strip()
        if self.expires_at is not None and (
            isinstance(self.expires_at, bool)
            or not isinstance(self.expires_at, (int, float))
        ):
            raise ValueError(f"无效的过期时间 expires_at: {self.expires_at!r}")
        if self.expires_at is not None:
            self.expires_at = float(self.expires_at)

        self.payload = _ensure_json_dict(
            self.payload,
            "payload",
        )
        self._validate_kind_payload()

    def _validate_kind_payload(self) -> None:
        if self.kind is WaitKind.APPROVAL:
            ids = self.payload.get("tool_call_ids")
            if (
                not isinstance(ids, list)
                or not ids
                or not all(isinstance(i, str) and i.strip() for i in ids)
            ):
                raise ValueError("APPROVAL 等待必须提供非空的 tool_call_ids 列表")
        elif self.kind is WaitKind.USER_INPUT:
            fields = self.payload.get("required_fields", [])
            if not isinstance(fields, list) or not all(
                isinstance(f, str) and f.strip() for f in fields
            ):
                raise ValueError("USER_INPUT 的 required_fields 必须是字符串列表")
        elif self.kind is WaitKind.EXTERNAL_SIGNAL:
            key = self.payload.get("signal_key")
            if not isinstance(key, str) or not key.strip():
                raise ValueError("EXTERNAL_SIGNAL 等待必须提供非空的 signal_key")

    @classmethod
    def from_pending_approval(
        cls,
        pending: PendingApproval,
        *,
        prompt: str = "等待高危操作人工审批",
        pending_tools: list[dict[str, Any]] | None = None,
        expires_at: float | None = None,
    ) -> WaitRecord:
        """复用 V1.0 的 PendingApproval，包装为 V2.0 统一等待记录。"""
        return cls(
            kind=WaitKind.APPROVAL,
            prompt=prompt,
            payload={
                "tool_call_ids": list(pending.tool_call_ids),
                "pending_approval": pending.to_record(),
                "pending_tools": copy.deepcopy(pending_tools or []),
            },
            expires_at=expires_at,
        )

    def to_pending_approval(self) -> PendingApproval:
        """无损还原 V1.0 PendingApproval，供原 HITL 恢复流程复用。"""
        if self.kind is not WaitKind.APPROVAL:
            raise ValueError("只有 APPROVAL 类型的等待记录才能还原 PendingApproval")
        raw_pending = self.payload.get("pending_approval")
        if not isinstance(raw_pending, dict):
            raise ValueError("等待记录中缺少 pending_approval 检查点数据")
        return PendingApproval.from_record(raw_pending)


