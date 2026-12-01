"""运行状态存储：协议定义、内存实现与本地原子 JSON 持久化。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Protocol

from agent.memory.store import validate_session_id
from agent.run_state import RUN_RECORD_VERSION, RunRecord

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")

class InvalidRunIdError(ValueError):
    """run_id 含非法字符、为空或存在路径穿越风险时抛出。"""


class RunStoreError(RuntimeError):
    """运行存储层的统一异常基类。"""


class RunNotFoundError(RunStoreError):
    """按 run_id 强制读取运行记录但目标不存在时抛出。"""


class UnsupportedRunVersionError(RunStoreError):
    """读取或写入不受支持的 RunRecord 版本号时抛出。"""


class RunRecordCorruptedError(RunStoreError):
    """持久化文件内容损坏、缺字段或 run_id 与文件标识不一致时抛出。"""


def validate_run_id(run_id: str) -> str:
    """校验 run_id 合法性，防止路径穿越和非法文件名。"""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise InvalidRunIdError(
            "run_id 只能包含字母、数字、下划线和短横线，长度 1~64"
        )
    return run_id


def _serialize_run_record(record: RunRecord) -> dict[str, Any]:
    """写入前校验标识与版本号，并导出可序列化字典。"""
    validate_run_id(record.run_id)
    validate_session_id(record.session_id)
    if (
        isinstance(record.version, bool)
        or not isinstance(record.version, int)
        or record.version != RUN_RECORD_VERSION
    ):
        raise UnsupportedRunVersionError(
            f"不支持写入运行记录版本: {record.version!r}，"
            f"当前支持版本 {RUN_RECORD_VERSION}"
        )
    return record.to_record()

def _deserialize_run_record(
    raw: Any,
    run_id_hint: str = "",
) -> RunRecord:
    """统一反序列化入口：严格核对版本号、结构完整性与标识一致性。"""
    label = run_id_hint or "unknown"
    if not isinstance(raw, dict):
        raise RunRecordCorruptedError(
            f"运行记录格式损坏({label}): 根节点必须是 JSON 对象"
        )
    if "version" not in raw:
        raise UnsupportedRunVersionError(
            f"运行记录缺少版本号({label})，当前支持版本 {RUN_RECORD_VERSION}"
        )
    raw_version = raw["version"]
    if (
        isinstance(raw_version, bool)
        or not isinstance(raw_version, int)
        or raw_version != RUN_RECORD_VERSION
    ):
        raise UnsupportedRunVersionError(
            f"不支持的运行记录版本({label}): {raw_version!r}，"
            f"当前支持版本 {RUN_RECORD_VERSION}"
        )
    try:
        record = RunRecord.from_record(raw)
    except ValueError as exc:
        raise RunRecordCorruptedError(
            f"运行记录内容损坏({label}): {exc}"
        ) from exc

    if run_id_hint and record.run_id != run_id_hint:
        raise RunRecordCorruptedError(
            f"运行记录标识不匹配: 期望 {run_id_hint}，实际 {record.run_id}"
        )
    return record

class RunStore(Protocol):
    """运行状态存储协议：屏蔽内存与硬盘/数据库差异。"""

    async def load(self, run_id: str) -> RunRecord | None:
        """按 run_id 读取运行记录；不存在返回 None。"""

    async def get(self, run_id: str) -> RunRecord:
        """按 run_id 强制读取运行记录；不存在抛出 RunNotFoundError。"""

    async def save(self, record: RunRecord) -> None:
        """原子保存或覆盖一条运行记录。"""

    async def delete(self, run_id: str) -> bool:
        """删除指定运行记录；存在并删除返回 True，否则 False。"""

    async def list_ids(self) -> list[str]:
        """列出全部已保存的 run_id（升序）。"""

    async def list_by_session(self, session_id: str) -> list[RunRecord]:
        """列出同一会话下的全部运行记录（按创建时间与 run_id 升序）。"""

class InMemoryRunStore:
    """内存运行存储：供单测与轻量场景使用，通过 JSON 往返实现深拷贝隔离。"""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}

    async def load(self, run_id: str) -> RunRecord | None:
        safe_id = validate_run_id(run_id)
        raw = self._data.get(safe_id)
        if raw is None:
            return None
        cloned = json.loads(json.dumps(raw))
        return _deserialize_run_record(
            cloned,
            run_id_hint=safe_id,
        )

    async def get(self, run_id: str) -> RunRecord:
        record = await self.load(run_id)
        if record is None:
            raise RunNotFoundError(f"未找到运行记录: {run_id}")
        return record

    async def save(self, record: RunRecord) -> None:
        payload = _serialize_run_record(record)
        self._data[record.run_id] = json.loads(json.dumps(payload))

    async def delete(self, run_id: str) -> bool:
        safe_id = validate_run_id(run_id)
        return self._data.pop(safe_id, None) is not None

    async def list_ids(self) -> list[str]:
        return sorted(self._data)

    async def list_by_session(self, session_id: str) -> list[RunRecord]:
        safe_sid = validate_session_id(session_id)
        matched: list[RunRecord] = []
        for run_id in sorted(self._data):
            record = await self.load(run_id)
            if record is not None and record.session_id == safe_sid:
                matched.append(record)
        matched.sort(key=lambda item: (item.created_at, item.run_id))
        return matched
    
class JsonFileRunStore:
    """本地 JSON 运行存储：每次运行独立文件，临时文件 + os.replace 原子落盘。"""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)

    def _path(self, run_id: str) -> Path:
        return self.directory / f"{validate_run_id(run_id)}.json"

    def _load_sync(self, run_id: str) -> RunRecord | None:
        safe_id = validate_run_id(run_id)
        path = self.directory / f"{safe_id}.json"
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RunRecordCorruptedError(
                f"运行记录 JSON 无法解析({safe_id}): {exc}"
            ) from exc
        return _deserialize_run_record(
            raw,
            run_id_hint=safe_id,
        )

    def _save_sync(self, record: RunRecord) -> None:
        payload = _serialize_run_record(record)
        path = self._path(record.run_id)
        path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )
        data = json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        )
        fd, tmp = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{record.run_id}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(
                fd,
                "w",
                encoding="utf-8",
            ) as fh:
                fh.write(data)
            os.replace(
                tmp,
                path,
            )
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _delete_sync(self, run_id: str) -> bool:
        path = self._path(run_id)
        if path.exists():
            path.unlink()
            return True
        return False

    def _list_ids_sync(self) -> list[str]:
        if not self.directory.exists():
            return []
        return sorted(p.stem for p in self.directory.glob("*.json"))

    def _list_by_session_sync(self, session_id: str) -> list[RunRecord]:
        safe_sid = validate_session_id(session_id)
        matched: list[RunRecord] = []
        for run_id in self._list_ids_sync():
            record = self._load_sync(run_id)
            if record is not None and record.session_id == safe_sid:
                matched.append(record)
        matched.sort(key=lambda item: (item.created_at, item.run_id))
        return matched

    async def load(self, run_id: str) -> RunRecord | None:
        return await asyncio.to_thread(
            self._load_sync,
            run_id,
        )

    async def get(self, run_id: str) -> RunRecord:
        record = await self.load(run_id)
        if record is None:
            raise RunNotFoundError(f"未找到运行记录: {run_id}")
        return record

    async def save(self, record: RunRecord) -> None:
        await asyncio.to_thread(
            self._save_sync,
            record,
        )

    async def delete(self, run_id: str) -> bool:
        return await asyncio.to_thread(
            self._delete_sync,
            run_id,
        )

    async def list_ids(self) -> list[str]:
        return await asyncio.to_thread(self._list_ids_sync)

    async def list_by_session(self, session_id: str) -> list[RunRecord]:
        return await asyncio.to_thread(
            self._list_by_session_sync,
            session_id,
        )
