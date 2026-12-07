"""副作用动作回执与防重：稳定 action_key、原子预占存储与中断后结果对账。"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

ACTION_RECEIPT_VERSION = 1
_ACTION_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")


class ActionReceiptError(RuntimeError):
    """动作回执层统一异常基类。"""


class InvalidActionKeyError(ActionReceiptError):
    """action_key 非法或存在路径穿越风险时抛出。"""


class ActionKeyConflictError(ActionReceiptError):
    """同一 action_key 被用于不同业务参数（args_digest 不一致）时抛出。"""

    def __init__(
        self,
        action_key: str,
        expected_digest: str,
        actual_digest: str,
    ) -> None:
        self.action_key = action_key
        self.expected_digest = expected_digest
        self.actual_digest = actual_digest
        super().__init__(
            f"动作标识冲突({action_key}): 已有参数摘要 {expected_digest[:12]} "
            f"与当前摘要 {actual_digest[:12]} 不一致，拒绝复用"
        )

class ActionReceiptCorruptedError(ActionReceiptError):
    """持久化的回执 JSON 损坏、版本不兼容或主键不一致时抛出。"""


class ActionReceiptStatus(str, Enum):
    """副作用动作回执的四态生命周期。"""

    PENDING = "PENDING"      # 写前预占（Write-Ahead Intent），动作尚未确认结束
    SUCCEEDED = "SUCCEEDED"  # 已确认执行成功（或经对账确认已生效）
    FAILED = "FAILED"        # 已确认执行失败且未产生可见写入
    UNKNOWN = "UNKNOWN"      # 超时/断连/取消/崩溃导致状态未知，必须核对

def validate_action_key(action_key: str) -> str:
    """校验 action_key 仅含安全字符，防止路径穿越和非法文件名。"""
    if not isinstance(action_key, str) or not _ACTION_KEY_RE.match(action_key):
        raise InvalidActionKeyError(
            "action_key 只能包含字母、数字、下划线和短横线，长度 1~128"
        )
    return action_key


def compute_args_digest(arguments: dict[str, Any]) -> str:
    """对业务参数做规范化 JSON 编码并计算 SHA-256 摘要（忽略 dict 键序）。"""
    canonical = json.dumps(
        arguments,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_action_key(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    run_id: str | None = None,
    session_id: str = "default",
    tenant_id: str = "default",
    tool_call_id: str | None = None,
) -> str:
    """生成跨进程/跨重启稳定的确定性动作标识（格式：act_<32位十六进制>）。

    默认按 (tenant_id, run_id or session_id, tool_name, args_digest) 生成，
    这样同一运行中断恢复后即使模型给出新的 tool_call_id，仍能命中原回执；
    若业务允许同 run 内同参数执行多次，可显式传入 tool_call_id 区分。
    """
    scope_id = run_id or session_id or "default"
    args_digest = compute_args_digest(arguments)
    parts = [
        tenant_id or "default",
        scope_id,
        tool_name,
        args_digest,
    ]
    if tool_call_id:
        parts.append(tool_call_id)
    digest = hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:32]
    return f"act_{digest}"


@dataclass
class ActionReceipt:
    """单次副作用动作的持久化回执。"""

    action_key: str
    tool_name: str
    args_digest: str
    tool_call_id: str = ""
    run_id: str | None = None
    session_id: str = "default"
    tenant_id: str = "default"
    user_id: str = "default"
    supports_idempotency: bool = False
    status: ActionReceiptStatus = ActionReceiptStatus.PENDING
    content: str = ""
    data: Any = None
    external_id: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    needs_verification: bool = False
    reconciled: bool = False
    reconcile_note: str | None = None
    attempts: int = 1
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    version: int = ACTION_RECEIPT_VERSION

    def __post_init__(self) -> None:
        validate_action_key(self.action_key)
        if not isinstance(self.status, ActionReceiptStatus):
            self.status = ActionReceiptStatus(self.status)
        if self.status is ActionReceiptStatus.UNKNOWN:
            self.needs_verification = True

    def clone(self) -> ActionReceipt:
        return copy.deepcopy(self)

    def to_record(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "action_key": self.action_key,
            "tool_name": self.tool_name,
            "args_digest": self.args_digest,
            "tool_call_id": self.tool_call_id,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "supports_idempotency": self.supports_idempotency,
            "status": self.status.value,
            "content": self.content,
            "data": copy.deepcopy(self.data),
            "external_id": self.external_id,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "needs_verification": self.needs_verification,
            "reconciled": self.reconciled,
            "reconcile_note": self.reconcile_note,
            "attempts": self.attempts,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(
        cls,
        raw: Any,
        *,
        expected_key: str | None = None,
    ) -> ActionReceipt:
        if not isinstance(raw, dict):
            raise ActionReceiptCorruptedError("回执内容必须是 JSON 对象")
        raw_version = raw.get("version")
        if (
            isinstance(raw_version, bool)
            or not isinstance(raw_version, int)
            or raw_version != ACTION_RECEIPT_VERSION
        ):
            raise ActionReceiptCorruptedError(
                f"不支持的回执版本: {raw_version!r}，当前支持 {ACTION_RECEIPT_VERSION}"
            )
        try:
            receipt = cls(
                action_key=str(raw["action_key"]),
                tool_name=str(raw["tool_name"]),
                args_digest=str(raw["args_digest"]),
                tool_call_id=str(raw.get("tool_call_id", "")),
                run_id=raw.get("run_id"),
                session_id=str(raw.get("session_id", "default")),
                tenant_id=str(raw.get("tenant_id", "default")),
                user_id=str(raw.get("user_id", "default")),
                supports_idempotency=bool(raw.get("supports_idempotency", False)),
                status=ActionReceiptStatus(raw["status"]),
                content=str(raw.get("content", "")),
                data=copy.deepcopy(raw.get("data")),
                external_id=raw.get("external_id"),
                error_type=raw.get("error_type"),
                error_message=raw.get("error_message"),
                needs_verification=bool(raw.get("needs_verification", False)),
                reconciled=bool(raw.get("reconciled", False)),
                reconcile_note=raw.get("reconcile_note"),
                attempts=int(raw.get("attempts", 1)),
                created_at=float(raw.get("created_at", 0.0)),
                updated_at=float(raw.get("updated_at", 0.0)),
                version=raw_version,
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise ActionReceiptCorruptedError(f"回执字段损坏: {exc}") from exc
        if expected_key is not None and receipt.action_key != expected_key:
            raise ActionReceiptCorruptedError(
                f"回执主键不匹配: 文件期望 {expected_key}，实际 {receipt.action_key}"
            )
        return receipt

@dataclass(frozen=True)
class ReconcileResult:
    """外部核对器（reconciler）返回的对账结论。"""

    status: ActionReceiptStatus
    content: str = ""
    data: Any = None
    external_id: str | None = None
    note: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        if self.status is ActionReceiptStatus.PENDING:
            raise ValueError("对账结果不能为 PENDING，请返回 SUCCEEDED / FAILED / UNKNOWN")


ActionReconciler = Callable[
    [ActionReceipt],
    ReconcileResult | Awaitable[ReconcileResult],
]


class ActionReceiptStore(Protocol):
    """动作回执存储协议（内存 / 本地 JSON / 后续可替换为数据库或 Redis）。"""

    async def get(self, action_key: str) -> ActionReceipt | None: ...

    async def save(self, receipt: ActionReceipt) -> None: ...

    async def claim(
        self,
        receipt: ActionReceipt,
    ) -> tuple[ActionReceipt, bool]:
        """原子预占：不存在则写入并返回 (receipt, True)；已存在则校验摘要后返回 (existing, False)。"""
        ...

    async def list_by_run(self, run_id: str) -> list[ActionReceipt]: ...


def _ensure_same_args(
    existing: ActionReceipt,
    incoming: ActionReceipt,
) -> None:
    if existing.args_digest != incoming.args_digest:
        raise ActionKeyConflictError(
            action_key=existing.action_key,
            expected_digest=existing.args_digest,
            actual_digest=incoming.args_digest,
        )


class InMemoryActionReceiptStore:
    """单进程内存回执存储（离线单测与演示使用）。"""

    def __init__(self) -> None:
        self._items: dict[str, ActionReceipt] = {}
        self._lock = asyncio.Lock()

    async def get(self, action_key: str) -> ActionReceipt | None:
        validate_action_key(action_key)
        async with self._lock:
            item = self._items.get(action_key)
            return item.clone() if item is not None else None

    async def save(self, receipt: ActionReceipt) -> None:
        validate_action_key(receipt.action_key)
        async with self._lock:
            saved = receipt.clone()
            saved.updated_at = time.time()
            self._items[saved.action_key] = saved

    async def claim(
        self,
        receipt: ActionReceipt,
    ) -> tuple[ActionReceipt, bool]:
        validate_action_key(receipt.action_key)
        async with self._lock:
            existing = self._items.get(receipt.action_key)
            if existing is not None:
                _ensure_same_args(
                    existing,
                    receipt,
                )
                return existing.clone(), False
            now = time.time()
            fresh = receipt.clone()
            fresh.created_at = now
            fresh.updated_at = now
            self._items[fresh.action_key] = fresh
            return fresh.clone(), True

    async def list_by_run(self, run_id: str) -> list[ActionReceipt]:
        async with self._lock:
            matched = [
                item.clone()
                for item in self._items.values()
                if item.run_id == run_id
            ]
        matched.sort(key=lambda r: r.created_at)
        return matched


class JsonFileActionReceiptStore:
    """本地原子 JSON 回执存储（每个 action_key 对应一个独立文件，支持跨重启对账）。"""

    def __init__(self, base_dir: str | Path) -> None:
        self.base_dir = Path(base_dir)
        self._lock = asyncio.Lock()

    def _path_for(self, action_key: str) -> Path:
        safe_key = validate_action_key(action_key)
        return self.base_dir / f"{safe_key}.json"

    def _read_sync(self, action_key: str) -> ActionReceipt | None:
        path = self._path_for(action_key)
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ActionReceiptCorruptedError(
                f"读取回执文件失败({action_key}): {exc}"
            ) from exc
        return ActionReceipt.from_record(
            raw,
            expected_key=action_key,
        )

    def _write_sync(self, receipt: ActionReceipt) -> None:
        self.base_dir.mkdir(
            parents=True,
            exist_ok=True,
        )
        target = self._path_for(receipt.action_key)
        payload = json.dumps(
            receipt.to_record(),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
            default=str,
        )
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.base_dir),
            prefix=f".{receipt.action_key}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(
                fd,
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(
                tmp_name,
                target,
            )
        except Exception:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise

    async def get(self, action_key: str) -> ActionReceipt | None:
        validate_action_key(action_key)
        async with self._lock:
            return await asyncio.to_thread(
                self._read_sync,
                action_key,
            )

    async def save(self, receipt: ActionReceipt) -> None:
        validate_action_key(receipt.action_key)
        saved = receipt.clone()
        saved.updated_at = time.time()
        async with self._lock:
            await asyncio.to_thread(
                self._write_sync,
                saved,
            )

    async def claim(
        self,
        receipt: ActionReceipt,
    ) -> tuple[ActionReceipt, bool]:
        validate_action_key(receipt.action_key)
        async with self._lock:
            existing = await asyncio.to_thread(
                self._read_sync,
                receipt.action_key,
            )
            if existing is not None:
                _ensure_same_args(
                    existing,
                    receipt,
                )
                return existing, False
            now = time.time()
            fresh = receipt.clone()
            fresh.created_at = now
            fresh.updated_at = now
            await asyncio.to_thread(
                self._write_sync,
                fresh,
            )
            return fresh.clone(), True

    def _list_by_run_sync(self, run_id: str) -> list[ActionReceipt]:
        if not self.base_dir.exists():
            return []
        matched: list[ActionReceipt] = []
        for path in self.base_dir.glob("*.json"):
            rec = self._read_sync(path.stem)
            if rec is not None and rec.run_id == run_id:
                matched.append(rec)
        matched.sort(key=lambda r: r.created_at)
        return matched

    async def list_by_run(self, run_id: str) -> list[ActionReceipt]:
        async with self._lock:
            return await asyncio.to_thread(
                self._list_by_run_sync,
                run_id,
            )

async def reconcile_receipt(
    store: ActionReceiptStore,
    action_key: str,
    reconciler: ActionReconciler,
) -> ActionReceipt:
    """对 PENDING / UNKNOWN 回执执行外部结果核对并原子落盘最新结论。"""
    receipt = await store.get(action_key)
    if receipt is None:
        raise ActionReceiptError(f"未找到待核对的动作回执: {action_key}")
    if receipt.status is ActionReceiptStatus.SUCCEEDED:
        return receipt

    outcome_or_coro = reconciler(receipt.clone())
    outcome = (
        await outcome_or_coro
        if inspect.isawaitable(outcome_or_coro)
        else outcome_or_coro
    )
    receipt.status = outcome.status
    receipt.reconciled = True
    receipt.reconcile_note = outcome.note
    if outcome.external_id is not None:
        receipt.external_id = outcome.external_id
    if outcome.data is not None:
        receipt.data = copy.deepcopy(outcome.data)
    if outcome.content:
        receipt.content = outcome.content

    if outcome.status is ActionReceiptStatus.SUCCEEDED:
        receipt.needs_verification = False
        receipt.error_type = None
        receipt.error_message = None
    elif outcome.status is ActionReceiptStatus.FAILED:
        receipt.needs_verification = False
        receipt.error_type = "reconciled_failed"
        receipt.error_message = outcome.error_message or outcome.note or "对账确认动作未生效"
    else:
        receipt.needs_verification = True
        receipt.error_type = "state_unknown"
        receipt.error_message = outcome.error_message or outcome.note or "对账仍无法确认动作状态"

    await store.save(receipt)
    return receipt.clone()