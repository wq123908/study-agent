
"""通用挂起与唤醒：统一承载审批（复用 HITL）、补输入与外部异步信号。"""
from __future__ import annotations

import copy
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from agent.observability.tracer import Trace
from agent.run_lifecycle import RunLifecycle
from agent.run_state import RunPhase, RunRecord
from agent.state import PendingApproval

if TYPE_CHECKING:
    from agent.engine.events import AgentEvent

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

@dataclass
class ResumeInput:
    """外部唤醒请求：携带 wait_id、等待类型与对应续跑载荷。"""

    wait_id: str
    kind: WaitKind
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.wait_id, str) or not self.wait_id.strip():
            raise ValueError("wait_id 不能为空")
        self.wait_id = self.wait_id.strip()
        if not isinstance(self.kind, WaitKind):
            try:
                self.kind = WaitKind(self.kind)
            except ValueError as exc:
                raise ValueError(f"无效的唤醒类型: {self.kind!r}") from exc
        self.payload = _ensure_json_dict(
            self.payload,
            "payload",
        )


@dataclass
class ResumeOutcome:
    """唤醒成功后的标准回执：打包最新运行记录、原等待单、事件与校验后的续跑数据。"""

    record: RunRecord
    wait: WaitRecord
    event: AgentEvent
    data: dict[str, Any]


def get_pending_wait(record: RunRecord) -> WaitRecord | None:
    """从 RunRecord.pending_wait 还原强类型 WaitRecord；无等待记录返回 None。"""
    if record.pending_wait is None:
        return None
    return WaitRecord.from_record(record.pending_wait)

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

    @classmethod
    def for_user_input(
        cls,
        prompt: str,
        *,
        required_fields: list[str] | None = None,
        expires_at: float | None = None,
    ) -> WaitRecord:
        return cls(
            kind=WaitKind.USER_INPUT,
            prompt=prompt,
            payload={"required_fields": list(required_fields or [])},
            expires_at=expires_at,
        )

    @classmethod
    def for_external_signal(
        cls,
        signal_key: str,
        *,
        prompt: str = "等待外部异步信号回执",
        metadata: dict[str, Any] | None = None,
        expires_at: float | None = None,
    ) -> WaitRecord:
        return cls(
            kind=WaitKind.EXTERNAL_SIGNAL,
            prompt=prompt,
            payload={"signal_key": signal_key, "metadata": copy.deepcopy(metadata or {})},
            expires_at=expires_at,
        )

    def to_record(self) -> dict[str, Any]:
        return {
            "wait_id": self.wait_id,
            "kind": self.kind.value,
            "prompt": self.prompt,
            "payload": copy.deepcopy(self.payload),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_record(
        cls,
        raw: dict[str, Any],
    ) -> WaitRecord:
        if not isinstance(raw, dict):
            raise ValueError("等待记录必须是字典对象")
        created_at = raw.get("created_at")
        if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
            raise ValueError(f"等待记录缺少有效 created_at: {created_at!r}")
        return cls(
            wait_id=raw.get("wait_id") if "wait_id" in raw else "",
            kind=raw.get("kind"),
            prompt=raw.get("prompt") if "prompt" in raw else "",
            payload=raw["payload"] if "payload" in raw else {},
            created_at=float(created_at),
            expires_at=raw.get("expires_at"),
        )   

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

def validate_resume_input(
    wait: WaitRecord,
    resume: ResumeInput,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """严格核对唤醒凭据与等待记录，通过后返回规范化的续跑数据。"""
    if resume.wait_id != wait.wait_id:
        raise WaitMismatchError(f"wait_id 不匹配: 期望 {wait.wait_id}，实际 {resume.wait_id}")
    if resume.kind is not wait.kind:
        raise WaitMismatchError(f"等待类型不匹配: 期望 {wait.kind.value}，实际 {resume.kind.value}")
    current = time.time() if now is None else now
    if wait.expires_at is not None and current > wait.expires_at:
        raise WaitMismatchError(f"等待记录 {wait.wait_id} 已过期")

    if wait.kind is WaitKind.APPROVAL:
        expected = wait.payload["tool_call_ids"]
        decisions = resume.payload.get("decisions")
        if not isinstance(decisions, dict):
            raise WaitMismatchError("APPROVAL 唤醒必须提供 decisions 字典")
        missing = [cid for cid in expected if cid not in decisions]
        extra = [cid for cid in decisions if cid not in expected]
        if missing or extra:
            raise WaitMismatchError(f"审批项不匹配: 缺失 {missing}，多余 {extra}")
        if not all(isinstance(decisions[cid], bool) for cid in expected):
            raise WaitMismatchError("审批决定必须全部为布尔值 True/False")
        return {
            "approved": [cid for cid in expected if decisions[cid]],
            "rejected": [cid for cid in expected if not decisions[cid]],
            "decisions": {cid: decisions[cid] for cid in expected},
        }

    if wait.kind is WaitKind.USER_INPUT:
        required = wait.payload.get("required_fields") or []
        missing = [
            f for f in required
            if resume.payload.get(f) is None
            or (isinstance(resume.payload.get(f), str) and not resume.payload[f].strip())
        ]
        if missing:
            raise WaitMismatchError(f"补输入缺少必填字段: {missing}")
        if not required and not resume.payload:
            raise WaitMismatchError("补输入 payload 不能为空")
        return copy.deepcopy(resume.payload)

    expected_key = wait.payload["signal_key"]
    actual_key = resume.payload.get("signal_key")
    if actual_key != expected_key:
        raise WaitMismatchError(f"signal_key 不匹配: 期望 {expected_key}，实际 {actual_key!r}")
    data = resume.payload.get("data")
    return {"signal_key": expected_key, "data": copy.deepcopy(data if data is not None else {})}

class RunWaitManager:
    """通用挂起与唤醒协调器：先验后改，校验通过后原子切回 RUNNING 并清零等待单。"""
    def __init__(self, lifecycle: RunLifecycle) -> None:
        self.lifecycle = lifecycle

    async def suspend(
        self,
        run_id: str,
        wait: WaitRecord,
        *,
        reason: str = "",
        trace: Trace | None = None,
    ) -> tuple[RunRecord, AgentEvent]:
        return await self.lifecycle.pause(
            run_id,
            reason=reason.strip() or f"wait:{wait.kind.value.lower()}",
            pending_wait=wait.to_record(),
            trace=trace,
        )

    async def resume(
        self,
        run_id: str,
        resume_input: ResumeInput,
        *,
        reason: str = "",
        trace: Trace | None = None,
        now: float | None = None,
    ) -> ResumeOutcome:
        record = await self.lifecycle.store.get(run_id)
        if record.phase is not RunPhase.WAITING:
            raise WaitMismatchError(f"运行 {run_id} 当前处于 {record.phase.value}，无法唤醒")
        wait = get_pending_wait(record)
        if wait is None:
            raise WaitMismatchError(f"运行 {run_id} 缺少有效的等待记录")
        data = validate_resume_input(
            wait,
            resume_input,
            now=now,
        )
        updated, event = await self.lifecycle.start(
            run_id,
            trace=trace,
            reason=reason.strip() or f"resume:{wait.kind.value.lower()}",
        )
        return ResumeOutcome(
            record=updated,
            wait=wait,
            event=event,
            data=data,
        )

