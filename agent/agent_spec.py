"""Agent 声明式定义、配置版本指纹、定义注册表与策略交集组合。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from agent.execution_policy import RetryPolicy, RunBudget
from agent.tools.base import RiskLevel, ToolContext, ToolSpec
from agent.tools.policy import (
    AuthorizationDecision,
    RuleBasedToolPolicy,
    ToolPolicy,
)

AGENT_SPEC_VERSION = 1
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


class AgentSpecError(ValueError):
    """Agent 定义字段非法、格式损坏或包含不可编码值时抛出。"""


class AgentVersionConflictError(AgentSpecError):
    """同一 (agent_id, version) 重复注册但 config_hash 不一致时抛出。"""


class AgentSpecNotFoundError(KeyError):
    """按 agent_id / version 在注册表中查无定义时抛出。"""


def _clean_agent_id(value: Any) -> str:
    if not isinstance(value, str) or not _AGENT_ID_RE.match(value.strip()):
        raise AgentSpecError(
            "agent_id 只能包含字母、数字、下划线和短横线，长度 1~64"
        )
    return value.strip()


def _clean_required_str(
    value: Any,
    field_name: str,
    *,
    max_len: int | None = None,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AgentSpecError(f"{field_name} 必须是非空字符串")
    cleaned = value.strip()
    if max_len is not None and len(cleaned) > max_len:
        raise AgentSpecError(f"{field_name} 长度不能超过 {max_len}")
    return cleaned


def _clean_optional_str(
    value: Any,
    field_name: str,
    *,
    allow_empty: bool = False,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AgentSpecError(f"{field_name} 必须是字符串或 None")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise AgentSpecError(f"{field_name} 不能为空白字符串")
    return cleaned


def _clean_frozenset(
    items: Iterable[str] | None,
    field_name: str,
) -> frozenset[str]:
    if items is None:
        return frozenset()
    if isinstance(items, (str, bytes)):
        raise AgentSpecError(f"{field_name} 必须是字符串集合或列表，不能直接传单个字符串")
    result: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise AgentSpecError(f"{field_name} 包含无效元素: {item!r}")
        result.add(item.strip())
    return frozenset(result)


def _clean_json_dict(
    value: Any,
    field_name: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AgentSpecError(f"{field_name} 必须是字典对象")
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise AgentSpecError(f"{field_name} 包含无法严格 JSON 编码的值: {exc}") from exc
    return json.loads(encoded)


def _clean_optional_int(
    value: Any,
    field_name: str,
    *,
    min_value: int = 1,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        raise AgentSpecError(f"{field_name} 必须是 >= {min_value} 的整数或 None")
    return value


def _clean_optional_float(
    value: Any,
    field_name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strict_gt: bool = False,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AgentSpecError(f"{field_name} 必须是数字或 None")
    num = float(value)
    if not math.isfinite(num):
        raise AgentSpecError(f"{field_name} 不能为 NaN 或 Infinity")
    if min_value is not None:
        if (strict_gt and num <= min_value) or (not strict_gt and num < min_value):
            op = ">" if strict_gt else ">="
            raise AgentSpecError(f"{field_name} 必须 {op} {min_value}")
    if max_value is not None and num > max_value:
        raise AgentSpecError(f"{field_name} 必须 <= {max_value}")
    return num


def _retry_to_dict(policy: RetryPolicy | None) -> dict[str, Any] | None:
    if policy is None:
        return None
    return {
        "max_retries": policy.max_retries,
        "base_delay": policy.base_delay,
        "max_delay": policy.max_delay,
        "read_only_only": policy.read_only_only,
    }


def _retry_from_dict(raw: Any) -> RetryPolicy | None:
    if raw is None:
        return None
    if isinstance(raw, RetryPolicy):
        return raw
    if not isinstance(raw, dict):
        raise AgentSpecError("retry_policy 必须是字典或 RetryPolicy")
    allowed_keys = {
        "max_retries",
        "base_delay",
        "max_delay",
        "read_only_only",
    }
    extra = sorted(set(raw) - allowed_keys)
    if extra:
        raise AgentSpecError(f"retry_policy 包含未知字段: {extra}")
    try:
        return RetryPolicy(**raw)
    except (TypeError, ValueError) as exc:
        raise AgentSpecError(f"retry_policy 非法: {exc}") from exc


def _budget_to_dict(budget: RunBudget | None) -> dict[str, Any] | None:
    if budget is None:
        return None
    return {
        "max_total_tokens": budget.max_total_tokens,
        "max_tool_calls": budget.max_tool_calls,
        "max_llm_calls": budget.max_llm_calls,
        "fail_on_loop_trip": budget.fail_on_loop_trip,
    }


def _budget_from_dict(raw: Any) -> RunBudget | None:
    if raw is None:
        return None
    if isinstance(raw, RunBudget):
        return raw
    if not isinstance(raw, dict):
        raise AgentSpecError("default_budget 必须是字典或 RunBudget")
    allowed_keys = {
        "max_total_tokens",
        "max_tool_calls",
        "max_llm_calls",
        "fail_on_loop_trip",
    }
    extra = sorted(set(raw) - allowed_keys)
    if extra:
        raise AgentSpecError(f"default_budget 包含未知字段: {extra}")
    try:
        return RunBudget(**raw)
    except (TypeError, ValueError) as exc:
        raise AgentSpecError(f"default_budget 非法: {exc}") from exc


def compute_config_hash(payload: dict[str, Any]) -> str:
    """对规范化定义字典计算确定性 SHA-256 短指纹（前缀 cfg_）。"""
    cleaned = {
        k: v
        for k, v in payload.items()
        if k != "config_hash"
    }
    canonical = json.dumps(
        cleaned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"cfg_{digest}"


@dataclass(frozen=True)
class AgentVersionRef:
    """运行记录与追踪关联的轻量配置版本引用。"""

    agent_id: str
    agent_version: str
    config_hash: str

    def to_record(self) -> dict[str, str]:
        return {
            "agent_id": self.agent_id,
            "agent_version": self.agent_version,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class CompositeToolPolicy:
    """多策略 AND 交集组合：全部策略允许才放行，首个拒绝立即短路返回。"""

    policies: tuple[ToolPolicy, ...]

    @staticmethod
    def merge(*policies: ToolPolicy | None) -> ToolPolicy | None:
        flat: list[ToolPolicy] = []
        for item in policies:
            if item is None:
                continue
            if isinstance(item, CompositeToolPolicy):
                flat.extend(item.policies)
            else:
                flat.append(item)
        if not flat:
            return None
        if len(flat) == 1:
            return flat[0]
        return CompositeToolPolicy(tuple(flat))

    def authorize(
        self,
        spec: ToolSpec,
        ctx: ToolContext,
    ) -> AuthorizationDecision:
        for policy in self.policies:
            decision = policy.authorize(
                spec,
                ctx,
            )
            if not decision.allowed:
                return decision
        return AuthorizationDecision(allowed=True)


@dataclass(frozen=True)
class AgentSpec:
    """不可变 Agent 声明式定义（不含密钥与运行期 IO 实例，可 JSON 序列化与算指纹）。"""

    agent_id: str
    version: str
    system_prompt: str
    name: str = ""
    description: str = ""
    model: str | None = None
    fallback_model: str | None = None
    temperature: float | None = None
    max_steps: int | None = None
    max_input_chars: int | None = None
    tool_timeout: float | None = None
    allowed_tools: frozenset[str] | None = None
    denied_tools: frozenset[str] = field(default_factory=frozenset)
    max_risk_level: RiskLevel | None = None
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    required_capabilities: frozenset[str] = field(default_factory=frozenset)
    retry_policy: RetryPolicy | None = None
    default_budget: RunBudget | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: int = AGENT_SPEC_VERSION

    def __post_init__(self) -> None:
        agent_id = _clean_agent_id(self.agent_id)
        version = _clean_required_str(
            self.version,
            "version",
            max_len=64,
        )
        system_prompt = _clean_required_str(
            self.system_prompt,
            "system_prompt",
        )
        name = (
            self.name.strip()
            if isinstance(self.name, str) and self.name.strip()
            else agent_id
        )
        if not isinstance(self.description, str):
            raise AgentSpecError("description 必须是字符串")
        description = self.description.strip()

        model = _clean_optional_str(
            self.model,
            "model",
        )
        fallback_model = _clean_optional_str(
            self.fallback_model,
            "fallback_model",
            allow_empty=True,
        )
        temperature = _clean_optional_float(
            self.temperature,
            "temperature",
            min_value=0.0,
            max_value=2.0,
        )
        max_steps = _clean_optional_int(
            self.max_steps,
            "max_steps",
            min_value=1,
        )
        max_input_chars = _clean_optional_int(
            self.max_input_chars,
            "max_input_chars",
            min_value=1,
        )
        tool_timeout = _clean_optional_float(
            self.tool_timeout,
            "tool_timeout",
            min_value=0.0,
            strict_gt=True,
        )

        # 严格区分 allowed_tools=None（不限制）与 frozenset()（禁用全部工具）
        allowed_tools = (
            None
            if self.allowed_tools is None
            else _clean_frozenset(
                self.allowed_tools,
                "allowed_tools",
            )
        )
        denied_tools = _clean_frozenset(
            self.denied_tools,
            "denied_tools",
        )
        max_risk_level = self.max_risk_level
        if max_risk_level is not None and not isinstance(max_risk_level, RiskLevel):
            try:
                max_risk_level = RiskLevel(max_risk_level)
            except ValueError as exc:
                raise AgentSpecError(
                    f"无效的 max_risk_level: {max_risk_level!r}"
                ) from exc

        input_schema = (
            None
            if self.input_schema is None
            else _clean_json_dict(
                self.input_schema,
                "input_schema",
            )
        )
        output_schema = (
            None
            if self.output_schema is None
            else _clean_json_dict(
                self.output_schema,
                "output_schema",
            )
        )
        required_capabilities = _clean_frozenset(
            self.required_capabilities,
            "required_capabilities",
        )
        retry_policy = _retry_from_dict(self.retry_policy)
        default_budget = _budget_from_dict(self.default_budget)
        metadata = _clean_json_dict(
            self.metadata,
            "metadata",
        )
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version != AGENT_SPEC_VERSION
        ):
            raise AgentSpecError(
                f"不支持的 schema_version: {self.schema_version!r}，"
                f"当前支持版本 {AGENT_SPEC_VERSION}"
            )

        object.__setattr__(self, "agent_id", agent_id)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "system_prompt", system_prompt)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "fallback_model", fallback_model)
        object.__setattr__(self, "temperature", temperature)
        object.__setattr__(self, "max_steps", max_steps)
        object.__setattr__(self, "max_input_chars", max_input_chars)
        object.__setattr__(self, "tool_timeout", tool_timeout)
        object.__setattr__(self, "allowed_tools", allowed_tools)
        object.__setattr__(self, "denied_tools", denied_tools)
        object.__setattr__(self, "max_risk_level", max_risk_level)
        object.__setattr__(self, "input_schema", input_schema)
        object.__setattr__(self, "output_schema", output_schema)
        object.__setattr__(self, "required_capabilities", required_capabilities)
        object.__setattr__(self, "retry_policy", retry_policy)
        object.__setattr__(self, "default_budget", default_budget)
        object.__setattr__(self, "metadata", metadata)

    def to_record(self, *, include_hash: bool = False) -> dict[str, Any]:
        """导出规范化可 JSON 序列化字典（集合统一排序以保证指纹确定性）。"""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "agent_id": self.agent_id,
            "version": self.version,
            "name": self.name,
            "description": self.description,
            "system_prompt": self.system_prompt,
            "model": self.model,
            "fallback_model": self.fallback_model,
            "temperature": self.temperature,
            "max_steps": self.max_steps,
            "max_input_chars": self.max_input_chars,
            "tool_timeout": self.tool_timeout,
            "allowed_tools": (
                None
                if self.allowed_tools is None
                else sorted(self.allowed_tools)
            ),
            "denied_tools": sorted(self.denied_tools),
            "max_risk_level": (
                self.max_risk_level.value
                if self.max_risk_level is not None
                else None
            ),
            "input_schema": copy.deepcopy(self.input_schema),
            "output_schema": copy.deepcopy(self.output_schema),
            "required_capabilities": sorted(self.required_capabilities),
            "retry_policy": _retry_to_dict(self.retry_policy),
            "default_budget": _budget_to_dict(self.default_budget),
            "metadata": copy.deepcopy(self.metadata),
        }
        if include_hash:
            payload["config_hash"] = compute_config_hash(payload)
        return payload

    @property
    def config_hash(self) -> str:
        """基于规范化定义内容的 SHA-256 短指纹。"""
        return compute_config_hash(self.to_record(include_hash=False))

    @property
    def version_ref(self) -> AgentVersionRef:
        return AgentVersionRef(
            agent_id=self.agent_id,
            agent_version=self.version,
            config_hash=self.config_hash,
        )

    def to_tool_policy(self) -> ToolPolicy | None:
        """将定义中的工具白名单/黑名单/风险上限转为 RuleBasedToolPolicy。"""
        if (
            self.allowed_tools is None
            and not self.denied_tools
            and self.max_risk_level is None
        ):
            return None
        return RuleBasedToolPolicy(
            allowed_tools=(
                None
                if self.allowed_tools is None
                else set(self.allowed_tools)
            ),
            denied_tools=set(self.denied_tools),
            max_risk_level=self.max_risk_level,
        )

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> AgentSpec:
        """从持久化字典严格恢复 AgentSpec；若携带 config_hash 则核对防篡改。"""
        if not isinstance(raw, dict):
            raise AgentSpecError("AgentSpec 记录必须是字典对象")
        declared_hash = raw.get("config_hash")
        spec = cls(
            schema_version=raw.get("schema_version", AGENT_SPEC_VERSION),
            agent_id=raw.get("agent_id", ""),
            version=raw.get("version", ""),
            name=raw.get("name", ""),
            description=raw.get("description", ""),
            system_prompt=raw.get("system_prompt", ""),
            model=raw.get("model"),
            fallback_model=raw.get("fallback_model"),
            temperature=raw.get("temperature"),
            max_steps=raw.get("max_steps"),
            max_input_chars=raw.get("max_input_chars"),
            tool_timeout=raw.get("tool_timeout"),
            allowed_tools=raw.get("allowed_tools"),
            denied_tools=raw.get("denied_tools") or (),
            max_risk_level=raw.get("max_risk_level"),
            input_schema=raw.get("input_schema"),
            output_schema=raw.get("output_schema"),
            required_capabilities=raw.get("required_capabilities") or (),
            retry_policy=_retry_from_dict(raw.get("retry_policy")),
            default_budget=_budget_from_dict(raw.get("default_budget")),
            metadata=raw.get("metadata") if raw.get("metadata") is not None else {},
        )
        if declared_hash is not None:
            if not isinstance(declared_hash, str) or declared_hash != spec.config_hash:
                raise AgentSpecError(
                    f"AgentSpec 指纹校验失败: 声明 {declared_hash!r}，"
                    f"实际 {spec.config_hash!r}"
                )
        return spec


class AgentCatalog:
    """内存 Agent 定义注册表：同 (agent_id, version) 同指纹幂等，异指纹拒绝覆盖。"""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], AgentSpec] = {}
        self._versions: dict[str, list[str]] = {}

    def register(self, spec: AgentSpec) -> AgentSpec:
        key = (spec.agent_id, spec.version)
        existing = self._entries.get(key)
        if existing is not None:
            if existing.config_hash == spec.config_hash:
                return existing
            raise AgentVersionConflictError(
                f"Agent {spec.agent_id}@{spec.version} 版本冲突: "
                f"已注册指纹 {existing.config_hash}，新指纹 {spec.config_hash}，"
                "请升级 version 后重新注册"
            )
        self._entries[key] = spec
        self._versions.setdefault(spec.agent_id, []).append(spec.version)
        return spec

    def get(
        self,
        agent_id: str,
        version: str | None = None,
    ) -> AgentSpec:
        versions = self._versions.get(agent_id)
        if not versions:
            raise AgentSpecNotFoundError(f"未注册的 agent_id: {agent_id!r}")
        target_version = versions[-1] if version is None else version
        spec = self._entries.get((agent_id, target_version))
        if spec is None:
            raise AgentSpecNotFoundError(
                f"未找到 Agent 定义: {agent_id}@{target_version}"
            )
        return spec

    def list_versions(self, agent_id: str) -> list[str]:
        return list(self._versions.get(agent_id, ()))

    def list_specs(self) -> list[AgentSpec]:
        result: list[AgentSpec] = []
        for aid in sorted(self._versions):
            for ver in self._versions[aid]:
                result.append(self._entries[(aid, ver)])
        return result

    def __contains__(self, key: str | tuple[str, str]) -> bool:
        if isinstance(key, tuple):
            return key in self._entries
        return key in self._versions

    def __len__(self) -> int:
        return len(self._entries)