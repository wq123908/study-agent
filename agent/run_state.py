"""独立运行记录：描述一次任务从创建、执行、等待到终态的独立生命周期。"""
from __future__ import annotations

import copy
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
 
RUN_RECORD_VERSION = 1

def _new_run_id() -> str:
    """生成带前缀的稳定运行标识，便于在日志中与 trace_id 区分。"""
    return f"run_{uuid.uuid4().hex[:16]}"

def _require_non_empty_str(
    raw: dict[str, Any],
    key: str,
) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"运行记录缺少有效的 {key}")
    return value.strip()

def _require_timestamp(
    raw: dict[str, Any],
    key: str,
) -> float:
    value = raw.get(key)
    # Python 中 bool 是 int 的子类，显式排除 True/False 被误当成时间戳
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"运行记录缺少有效的时间戳 {key}: {value!r}")
    return float(value)

def _require_optional_timestamp(
    raw: dict[str, Any],
    key: str,
) -> float | None:
    if key not in raw or raw[key] is None:
        return None
    return _require_timestamp(
        raw,
        key,
    )

def _clean_trace_ids(raw_ids: Any) -> list[str]:
    """校验并按顺序去重 trace_ids，保留单次运行关联的多条执行追踪。"""
    if not isinstance(raw_ids, list):
        raise ValueError("trace_ids 必须是字符串列表")
    cleaned: list[str] = []
    for item in raw_ids:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"trace_ids 包含无效标识: {item!r}")
        tid = item.strip()
        if tid not in cleaned:
            cleaned.append(tid)
    return cleaned

def _clean_optional_str(
    value: Any,
    key: str,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"运行记录的 {key} 必须是非空字符串或 None")
    return value.strip()

class RunPhase(str, Enum):
    """一次任务执行的生命周期阶段（与 SessionState.RunStatus 并列演进）。"""

    CREATED = "CREATED"        # 已接收任务，尚未开始执行
    RUNNING = "RUNNING"        # 正在执行推理或工具调用
    WAITING = "WAITING"        # 挂起等待（如人工审批、补输入或外部信号）
    COMPLETED = "COMPLETED"    # 程序正常走到终点（任务成败由 13.3 结果契约判定）
    FAILED = "FAILED"          # 执行因不可恢复异常中止
    CANCELLED = "CANCELLED"    # 收到取消请求后终止

@dataclass
class RunRecord:
    """单次运行的独立记录：同一会话下的多次运行各自持有独立标识、阶段与时间戳。"""

    session_id: str
    run_id: str = field(default_factory=_new_run_id)
    version: int = RUN_RECORD_VERSION
    phase: RunPhase = RunPhase.CREATED
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    trace_ids: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    pending_wait: dict[str, Any] | None = None
    deadline_at: float | None = None
    checkpoint: dict[str, Any] | None = None
    agent_id: str | None = None
    agent_version: str | None = None
    config_hash: str | None = None


    def __post_init__(self) -> None:
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError("session_id 不能为空")

        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise ValueError("run_id 不能为空")

        self.session_id = self.session_id.strip()

        self.run_id = self.run_id.strip()

        if not isinstance(self.phase, RunPhase):
            try:
                self.phase = RunPhase(self.phase)
            except ValueError as exc:
                raise ValueError(f"无效的运行阶段: {self.phase!r}") from exc

        self.trace_ids = _clean_trace_ids(self.trace_ids)

        if self.result is not None:
            if not isinstance(self.result, dict):
                raise ValueError("result 必须是字典对象或 None")
            self.result = copy.deepcopy(self.result)

        if self.pending_wait is not None:
            if not isinstance(self.pending_wait, dict):
                raise ValueError("pending_wait 必须是字典对象或 None")
            self.pending_wait = copy.deepcopy(self.pending_wait)

        if self.deadline_at is not None:
            if isinstance(self.deadline_at, bool) or not isinstance(self.deadline_at, (int, float)):
                raise ValueError(f"无效的截止时间 deadline_at: {self.deadline_at!r}")
            self.deadline_at = float(self.deadline_at)
        if self.checkpoint is not None:
            if not isinstance(self.checkpoint, dict):
                raise ValueError("checkpoint 必须是字典对象或 None")
            self.checkpoint = copy.deepcopy(self.checkpoint)
        self.agent_id = _clean_optional_str(
            self.agent_id,
            "agent_id",
        )
        self.agent_version = _clean_optional_str(
            self.agent_version,
            "agent_version",
        )
        self.config_hash = _clean_optional_str(
            self.config_hash,
            "config_hash",
        )

    @property
    def is_terminal(self) -> bool:
        """判断当前运行是否已进入不可逆终态。"""
        return self.phase in (
            RunPhase.COMPLETED,
            RunPhase.FAILED,
            RunPhase.CANCELLED,
        )

    @property
    def latest_trace_id(self) -> str | None:
        """返回最近一次执行或恢复关联的 trace_id。"""
        return self.trace_ids[-1] if self.trace_ids else None

    def to_record(self) -> dict[str, Any]:
        """导出可 JSON 序列化的持久化字典，显式携带记录版本号。"""
        return {
            "version": self.version,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "phase": self.phase.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "trace_ids": list(self.trace_ids),
            "result": copy.deepcopy(self.result) if self.result is not None else None,
            "pending_wait": (
                copy.deepcopy(self.pending_wait)
                if self.pending_wait is not None
                else None
            ),
            "deadline_at": self.deadline_at,
            "checkpoint": (
                copy.deepcopy(self.checkpoint)
                if self.checkpoint is not None
                else None
            ),
            "agent_id": self.agent_id,
            "agent_version": self.agent_version,
            "config_hash": self.config_hash,
        }

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> RunRecord:
        """从持久化字典严格恢复原运行记录；缺失关键标识或非法阶段立刻抛错。"""
        if not isinstance(raw, dict):
            raise ValueError("运行记录必须是字典对象")

        run_id = _require_non_empty_str(
            raw,
            "run_id",
        )
        session_id = _require_non_empty_str(
            raw,
            "session_id",
        )
        raw_phase = raw.get("phase")
        if not isinstance(raw_phase, str):
            raise ValueError(f"无效的运行阶段: {raw_phase!r}")
        try:
            phase = RunPhase(raw_phase)
        except ValueError as exc:
            raise ValueError(f"无效的运行阶段: {raw_phase!r}") from exc

        created_at = _require_timestamp(
            raw,
            "created_at",
        )
        updated_at = (
            _require_timestamp(
                raw,
                "updated_at",
            )
            if "updated_at" in raw
            else created_at
        )
        finished_at = _require_optional_timestamp(
            raw,
            "finished_at",
        )
        trace_ids = _clean_trace_ids(raw.get("trace_ids", []))
        raw_result = raw.get("result")
        if raw_result is not None and not isinstance(raw_result, dict):
            raise ValueError("运行记录的 result 必须是字典对象或 None")
        raw_wait = raw.get("pending_wait")
        if raw_wait is not None and not isinstance(raw_wait, dict):
            raise ValueError("运行记录的 pending_wait 必须是字典对象或 None")
        deadline_at = _require_optional_timestamp(
            raw,
            "deadline_at",
        )
        raw_checkpoint = raw.get("checkpoint")
        if raw_checkpoint is not None and not isinstance(raw_checkpoint, dict):
            raise ValueError("运行记录的 checkpoint 必须是字典对象或 None")
        agent_id = _clean_optional_str(
            raw.get("agent_id"),
            "agent_id",
        )
        agent_version = _clean_optional_str(
            raw.get("agent_version"),
            "agent_version",
        )
        config_hash = _clean_optional_str(
            raw.get("config_hash"),
            "config_hash",
        )
        raw_version = raw.get(
            "version",
            RUN_RECORD_VERSION,
        )
        if (
            isinstance(raw_version, bool)
            or not isinstance(raw_version, int)
            or raw_version < 1
        ):
            raise ValueError(f"无效的记录版本: {raw_version!r}")

        return cls(
            session_id=session_id,
            run_id=run_id,
            phase=phase,
            created_at=created_at,
            updated_at=updated_at,
            finished_at=finished_at,
            trace_ids=trace_ids,
            result=copy.deepcopy(raw_result) if raw_result is not None else None,
            version=raw_version,
            pending_wait=(
                copy.deepcopy(raw_wait)
                if raw_wait is not None
                else None
            ),
            deadline_at=deadline_at,
            checkpoint=(
                copy.deepcopy(raw_checkpoint)
                if raw_checkpoint is not None
                else None
            ),     
            agent_id=agent_id,
            agent_version=agent_version,
            config_hash=config_hash,        
        )          