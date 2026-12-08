"""上下文与知识接口：来源标识、访问范围隔离、有效期/撤回策略、BM25 检索与预算裁剪。"""
from __future__ import annotations

import copy
import json
import math
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

from agent.llm.token_counter import count_text_tokens
from agent.memory.long_term import tokenize


def _new_item_id() -> str:
    return f"kn_{uuid.uuid4().hex[:12]}"


def _clean_str_set(
    items: Iterable[str] | None,
    field_name: str,
) -> frozenset[str]:
    if items is None:
        return frozenset()
    if isinstance(items, (str, bytes)):
        raise ValueError(f"{field_name} 必须是字符串集合或列表，不能直接传单个字符串")
    cleaned: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} 包含无效元素: {item!r}")
        cleaned.add(item.strip())
    return frozenset(cleaned)


def _clean_optional_str(
    value: Any,
    field_name: str,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必须是非空字符串或 None")
    return value.strip()


def _clean_optional_timestamp(
    value: Any,
    field_name: str,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} 必须是数字时间戳或 None")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{field_name} 不能为 NaN 或 Infinity")
    return num


def _clean_json_dict(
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
        raise ValueError(f"{field_name} 包含无法严格 JSON 编码的值: {exc}") from exc
    return json.loads(encoded)


class LifecycleHandling(str, Enum):
    """过期或已撤回知识条目的处理策略。"""

    EXCLUDE = "EXCLUDE"    # 默认：直接过滤并记入 excluded_sources
    ANNOTATE = "ANNOTATE"  # 保留注入，但在文本前显式标注失效状态
    FAIL = "FAIL"          # 严格模式：命中即抛 KnowledgeError 中止组装


class KnowledgeError(RuntimeError):
    """知识策略命中阻断条件（如 FAIL 策略下遇到过期/已撤回条目）时抛出。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        item_id: str,
        source_id: str,
    ) -> None:
        self.code = code
        self.item_id = item_id
        self.source_id = source_id
        super().__init__(message)


@dataclass(frozen=True)
class KnowledgeSource:
    """知识来源元数据（用于回答引用溯源与阶段 17 证据评分）。"""

    source_id: str
    kind: str = "document"   # document / policy / memory_l2 / memory_l3 / api
    title: str = ""
    uri: str = ""
    version: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.source_id, str) or not self.source_id.strip():
            raise ValueError("source_id 不能为空")
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("source.kind 不能为空")
        object.__setattr__(self, "source_id", self.source_id.strip())
        object.__setattr__(self, "kind", self.kind.strip())
        object.__setattr__(self, "title", (self.title or "").strip())
        object.__setattr__(self, "uri", (self.uri or "").strip())
        object.__setattr__(self, "version", (self.version or "").strip())

    def to_record(self) -> dict[str, str]:
        return {
            "source_id": self.source_id,
            "kind": self.kind,
            "title": self.title,
            "uri": self.uri,
            "version": self.version,
        }

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> KnowledgeSource:
        if not isinstance(raw, dict):
            raise ValueError("KnowledgeSource 必须是字典对象")
        return cls(
            source_id=raw.get("source_id", ""),
            kind=raw.get("kind", "document"),
            title=raw.get("title", ""),
            uri=raw.get("uri", ""),
            version=raw.get("version", ""),
        )


@dataclass(frozen=True)
class AccessScope:
    """访问范围：既用于声明知识条目的可见边界，也用于表达请求方身份范围。"""

    tenant_id: str | None = None
    user_id: str | None = None
    roles: frozenset[str] = field(default_factory=frozenset)
    namespaces: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "tenant_id",
            _clean_optional_str(
                self.tenant_id,
                "tenant_id",
            ),
        )
        object.__setattr__(
            self,
            "user_id",
            _clean_optional_str(
                self.user_id,
                "user_id",
            ),
        )
        object.__setattr__(
            self,
            "roles",
            _clean_str_set(
                self.roles,
                "roles",
            ),
        )
        object.__setattr__(
            self,
            "namespaces",
            _clean_str_set(
                self.namespaces,
                "namespaces",
            ),
        )

    def allows(self, requester: AccessScope) -> bool:
        """判定请求方 requester 是否满足当前条目的全部范围约束（AND 关系）。"""
        if self.tenant_id is not None and requester.tenant_id != self.tenant_id:
            return False
        if self.user_id is not None and requester.user_id != self.user_id:
            return False
        if self.roles and not (self.roles & requester.roles):
            return False
        if self.namespaces and not (self.namespaces & requester.namespaces):
            return False
        return True

    @classmethod
    def from_tool_context(cls, ctx: Any) -> AccessScope:
        """从 ToolContext 提取访问范围（鸭子类型读取，避免循环导入）。"""
        if ctx is None:
            return cls()
        extras = getattr(ctx, "extras", None) or {}
        raw_ns = extras.get("namespaces") if isinstance(extras, dict) else None
        return cls(
            tenant_id=getattr(ctx, "tenant_id", None),
            user_id=getattr(ctx, "user_id", None),
            roles=getattr(ctx, "roles", ()),
            namespaces=raw_ns,
        )

    def to_record(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "roles": sorted(self.roles),
            "namespaces": sorted(self.namespaces),
        }

    @classmethod
    def from_record(cls, raw: dict[str, Any] | None) -> AccessScope:
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("AccessScope 必须是字典对象或 None")
        return cls(
            tenant_id=raw.get("tenant_id"),
            user_id=raw.get("user_id"),
            roles=raw.get("roles") or (),
            namespaces=raw.get("namespaces") or (),
        )


@dataclass
class KnowledgeItem:
    """带来源、访问范围、有效期与撤回状态的知识条目。"""

    content: str
    source: KnowledgeSource
    item_id: str = field(default_factory=_new_item_id)
    scope: AccessScope = field(default_factory=AccessScope)
    created_at: float = field(default_factory=time.time)
    expires_at: float | None = None
    revoked: bool = False
    revoked_at: float | None = None
    revoke_reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.content, str) or not self.content.strip():
            raise ValueError("知识条目 content 不能为空")
        self.content = self.content.strip()
        if not isinstance(self.item_id, str) or not self.item_id.strip():
            raise ValueError("item_id 不能为空")
        self.item_id = self.item_id.strip()
        if not isinstance(self.source, KnowledgeSource):
            self.source = KnowledgeSource.from_record(self.source)
        if not isinstance(self.scope, AccessScope):
            self.scope = AccessScope.from_record(self.scope)
        cleaned_created_at = _clean_optional_timestamp(
            self.created_at,
            "created_at",
        )
        self.created_at = (
            time.time() if cleaned_created_at is None else cleaned_created_at
        )
        self.expires_at = _clean_optional_timestamp(
            self.expires_at,
            "expires_at",
        )
        if not isinstance(self.revoked, bool):
            raise ValueError("revoked 必须是布尔值")
        self.revoked_at = _clean_optional_timestamp(
            self.revoked_at,
            "revoked_at",
        )
        self.revoke_reason = (self.revoke_reason or "").strip()
        self.metadata = _clean_json_dict(
            self.metadata,
            "metadata",
        )

    def is_expired(self, now: float | None = None) -> bool:
        if self.expires_at is None:
            return False
        current = time.time() if now is None else float(now)
        return current >= self.expires_at

    def to_record(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "content": self.content,
            "source": self.source.to_record(),
            "scope": self.scope.to_record(),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "revoke_reason": self.revoke_reason,
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> KnowledgeItem:
        if not isinstance(raw, dict):
            raise ValueError("KnowledgeItem 记录必须是字典对象")
        return cls(
            item_id=raw.get("item_id", ""),
            content=raw.get("content", ""),
            source=KnowledgeSource.from_record(raw.get("source") or {}),
            scope=AccessScope.from_record(raw.get("scope")),
            created_at=raw.get("created_at", time.time()),
            expires_at=raw.get("expires_at"),
            revoked=raw.get("revoked", False),
            revoked_at=raw.get("revoked_at"),
            revoke_reason=raw.get("revoke_reason", ""),
            metadata=raw.get("metadata") if raw.get("metadata") is not None else {},
        )


@dataclass(frozen=True)
class ContextSourceRef:
    """单次上下文组装中采用或排除的来源追踪条目（统一覆盖 L2 / L3 / 知识库）。"""

    layer: str           # "L2_SUMMARY" | "L3_FACT" | "KNOWLEDGE"
    source_id: str
    item_id: str = ""
    kind: str = "document"
    title: str = ""
    version: str = ""
    uri: str = ""
    status: str = "active"  # active | expired_annotated | revoked_annotated | excluded
    reason: str = ""        # scope_denied | expired | revoked | budget_exceeded
    score: float = 0.0
    tokens: int = 0

    def to_record(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "source_id": self.source_id,
            "item_id": self.item_id,
            "kind": self.kind,
            "title": self.title,
            "version": self.version,
            "uri": self.uri,
            "status": self.status,
            "reason": self.reason,
            "score": round(self.score, 4),
            "tokens": self.tokens,
        }


@dataclass(frozen=True)
class KnowledgePolicy:
    """知识与分层上下文治理策略。"""

    expired_handling: LifecycleHandling = LifecycleHandling.EXCLUDE
    revoked_handling: LifecycleHandling = LifecycleHandling.EXCLUDE
    max_items: int | None = 5
    max_tokens: int | None = 1200
    include_l2_summary: bool = True
    include_l3_facts: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.expired_handling, LifecycleHandling):
            object.__setattr__(
                self,
                "expired_handling",
                LifecycleHandling(self.expired_handling),
            )
        if not isinstance(self.revoked_handling, LifecycleHandling):
            object.__setattr__(
                self,
                "revoked_handling",
                LifecycleHandling(self.revoked_handling),
            )
        for name, val in (
            ("max_items", self.max_items),
            ("max_tokens", self.max_tokens),
        ):
            if val is not None and (
                isinstance(val, bool) or not isinstance(val, int) or val < 0
            ):
                raise ValueError(f"{name} 必须是 >= 0 的整数或 None")


@dataclass(frozen=True)
class ScoredKnowledge:
    """检索返回的候选条目与 BM25 相关度得分。"""

    item: KnowledgeItem
    score: float


@dataclass(frozen=True)
class SelectedKnowledgeEntry:
    """通过策略与预算校验、实际注入上下文的知识条目。"""

    item: KnowledgeItem
    rendered_text: str
    ref: ContextSourceRef


@dataclass(frozen=True)
class KnowledgeSelection:
    """知识选择结果：含采用条目、排除审计列表与占用 Token 数。"""

    selected: tuple[SelectedKnowledgeEntry, ...]
    excluded: tuple[ContextSourceRef, ...]
    tokens_used: int


class KnowledgeStore(Protocol):
    """知识存储协议：可替换为向量库、全文检索或远程知识服务（V2.5 扩展点）。"""

    def add(self, item: KnowledgeItem) -> KnowledgeItem:
        """写入或覆盖一条知识条目。"""

    def get(self, item_id: str) -> KnowledgeItem | None:
        """按 item_id 读取知识条目（返回深拷贝副本）。"""

    def revoke(
        self,
        item_id: str,
        *,
        reason: str = "",
        now: float | None = None,
    ) -> bool:
        """将指定条目（或未找到返回 False）标记为已撤回。"""

    def revoke_source(
        self,
        source_id: str,
        *,
        reason: str = "",
        now: float | None = None,
    ) -> int:
        """按 source_id 批量撤回同一来源下的全部条目，返回受影响数量。"""

    def delete(self, item_id: str) -> bool:
        """物理删除指定条目。"""

    def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
    ) -> list[ScoredKnowledge]:
        """按相关度返回候选条目（不做范围/失效裁剪，交由 select_knowledge 统一治理）。"""


class InMemoryKnowledgeStore:
    """线程安全的内存 BM25 知识存储（深拷贝隔离，零外部依赖）。"""

    def __init__(
        self,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> None:
        self.k1 = k1
        self.b = b
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []

    def add(self, item: KnowledgeItem) -> KnowledgeItem:
        raw = item.to_record()
        with self._lock:
            if item.item_id not in self._items:
                self._order.append(item.item_id)
            self._items[item.item_id] = raw
        return KnowledgeItem.from_record(copy.deepcopy(raw))

    def get(self, item_id: str) -> KnowledgeItem | None:
        with self._lock:
            raw = self._items.get(item_id)
            if raw is None:
                return None
            return KnowledgeItem.from_record(copy.deepcopy(raw))

    def revoke(
        self,
        item_id: str,
        *,
        reason: str = "",
        now: float | None = None,
    ) -> bool:
        ts = time.time() if now is None else float(now)
        with self._lock:
            raw = self._items.get(item_id)
            if raw is None:
                return False
            raw["revoked"] = True
            raw["revoked_at"] = ts
            raw["revoke_reason"] = (reason or "").strip()
            return True

    def revoke_source(
        self,
        source_id: str,
        *,
        reason: str = "",
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else float(now)
        target = (source_id or "").strip()
        count = 0
        with self._lock:
            for raw in self._items.values():
                if raw["source"]["source_id"] == target and not raw["revoked"]:
                    raw["revoked"] = True
                    raw["revoked_at"] = ts
                    raw["revoke_reason"] = (reason or "").strip()
                    count += 1
        return count

    def delete(self, item_id: str) -> bool:
        with self._lock:
            if item_id not in self._items:
                return False
            del self._items[item_id]
            self._order = [i for i in self._order if i != item_id]
            return True

    def list_items(self) -> list[KnowledgeItem]:
        with self._lock:
            return [
                KnowledgeItem.from_record(copy.deepcopy(self._items[i]))
                for i in self._order
                if i in self._items
            ]

    def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
    ) -> list[ScoredKnowledge]:
        items = self.list_items()
        if not items:
            return []
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            result = [ScoredKnowledge(item=it, score=0.0) for it in items]
            return result if top_k is None else result[:top_k]

        q_tokens = set(tokenize(cleaned_query))
        if not q_tokens:
            return []

        docs = [tokenize(f"{it.source.title} {it.content}") for it in items]
        avg_len = sum(len(d) for d in docs) / len(docs) or 1.0
        df: Counter[str] = Counter()
        for doc in docs:
            df.update(set(doc))
        total_docs = len(docs)

        scored: list[tuple[float, int, KnowledgeItem]] = []
        for idx, (item, doc) in enumerate(zip(items, docs)):
            tf = Counter(doc)
            score = 0.0
            for term in q_tokens:
                if term not in tf:
                    continue
                idf = math.log(
                    1 + (total_docs - df[term] + 0.5) / (df[term] + 0.5)
                )
                freq = tf[term]
                denom = freq + self.k1 * (
                    1 - self.b + self.b * len(doc) / avg_len
                )
                score += idf * freq * (self.k1 + 1) / denom
            if score > 0:
                scored.append((score, idx, item))

        scored.sort(key=lambda row: (-row[0], row[1]))
        hits = [
            ScoredKnowledge(item=item, score=score)
            for score, _, item in scored
        ]
        return hits if top_k is None else hits[:top_k]


def _make_ref(
    item: KnowledgeItem,
    *,
    status: str,
    reason: str = "",
    score: float = 0.0,
    tokens: int = 0,
) -> ContextSourceRef:
    return ContextSourceRef(
        layer="KNOWLEDGE",
        source_id=item.source.source_id,
        item_id=item.item_id,
        kind=item.source.kind,
        title=item.source.title,
        version=item.source.version,
        uri=item.source.uri,
        status=status,
        reason=reason,
        score=score,
        tokens=tokens,
    )


def select_knowledge(
    store: KnowledgeStore,
    query: str,
    *,
    requester: AccessScope | None = None,
    policy: KnowledgePolicy | None = None,
    now: float | None = None,
) -> KnowledgeSelection:
    """按 访问范围 → 撤回策略 → 过期策略 → 条数/Token 预算 的固定顺序筛选知识条目。"""
    active_scope = requester or AccessScope()
    active_policy = policy or KnowledgePolicy()
    current_time = time.time() if now is None else float(now)

    candidates = store.search(
        query,
        top_k=None,
    )
    selected: list[SelectedKnowledgeEntry] = []
    excluded: list[ContextSourceRef] = []
    tokens_used = 0

    for cand in candidates:
        item = cand.item
        # 1. 访问范围优先拦截，防止跨租户/越权探测已撤回或过期条目
        if not item.scope.allows(active_scope):
            excluded.append(
                _make_ref(
                    item,
                    status="excluded",
                    reason="scope_denied",
                    score=cand.score,
                )
            )
            continue

        status = "active"
        prefix = ""

        # 2. 撤回策略（优先级高于自然过期）
        if item.revoked:
            handling = active_policy.revoked_handling
            if handling is LifecycleHandling.EXCLUDE:
                excluded.append(
                    _make_ref(
                        item,
                        status="excluded",
                        reason="revoked",
                        score=cand.score,
                    )
                )
                continue
            if handling is LifecycleHandling.FAIL:
                raise KnowledgeError(
                    "knowledge_revoked",
                    f"知识条目 {item.item_id}（来源 {item.source.source_id}）已撤回: "
                    f"{item.revoke_reason or '无说明'}",
                    item_id=item.item_id,
                    source_id=item.source.source_id,
                )
            status = "revoked_annotated"
            detail = f":{item.revoke_reason}" if item.revoke_reason else ""
            prefix = f"[已撤回{detail}] "

        # 3. 过期策略
        elif item.is_expired(current_time):
            handling = active_policy.expired_handling
            if handling is LifecycleHandling.EXCLUDE:
                excluded.append(
                    _make_ref(
                        item,
                        status="excluded",
                        reason="expired",
                        score=cand.score,
                    )
                )
                continue
            if handling is LifecycleHandling.FAIL:
                raise KnowledgeError(
                    "knowledge_expired",
                    f"知识条目 {item.item_id}（来源 {item.source.source_id}）已过期",
                    item_id=item.item_id,
                    source_id=item.source.source_id,
                )
            status = "expired_annotated"
            prefix = "[已过期] "

        ver_tag = f"@{item.source.version}" if item.source.version else ""
        rendered = f"- [{item.source.source_id}{ver_tag}] {prefix}{item.content}"
        line_tokens = count_text_tokens(rendered) + 1

        # 4. 条数与 Token 预算裁剪
        if (
            active_policy.max_items is not None
            and len(selected) >= active_policy.max_items
        ):
            excluded.append(
                _make_ref(
                    item,
                    status="excluded",
                    reason="budget_exceeded",
                    score=cand.score,
                    tokens=line_tokens,
                )
            )
            continue
        if (
            active_policy.max_tokens is not None
            and tokens_used + line_tokens > active_policy.max_tokens
        ):
            excluded.append(
                _make_ref(
                    item,
                    status="excluded",
                    reason="budget_exceeded",
                    score=cand.score,
                    tokens=line_tokens,
                )
            )
            continue

        ref = _make_ref(
            item,
            status=status,
            score=cand.score,
            tokens=line_tokens,
        )
        selected.append(
            SelectedKnowledgeEntry(
                item=item,
                rendered_text=rendered,
                ref=ref,
            )
        )
        tokens_used += line_tokens

    return KnowledgeSelection(
        selected=tuple(selected),
        excluded=tuple(excluded),
        tokens_used=tokens_used,
    )