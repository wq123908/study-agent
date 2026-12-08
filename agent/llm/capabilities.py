"""模型能力档案与主备模型兼容性校验。"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ModelCapability(str, Enum):
    """标准模型能力标识。"""

    STREAMING = "streaming"                  # 支持流式分片输出
    TOOL_CALLING = "tool_calling"            # 支持 OpenAI Function Calling
    STRUCTURED_OUTPUT = "structured_output"  # 支持 JSON Schema 结构化输出
    REASONING = "reasoning"                  # 支持显式思考链 reasoning_content
    SYSTEM_PROMPT = "system_prompt"          # 支持 system 角色消息
    JSON_MODE = "json_mode"                  # 支持基础 JSON 对象输出模式


def _normalize_cap(cap: str | ModelCapability) -> str:
    if isinstance(cap, ModelCapability):
        return cap.value
    if not isinstance(cap, str) or not cap.strip():
        raise ValueError(f"无效的模型能力标识: {cap!r}")
    return cap.strip().lower()


def _clean_cap_set(
    items: Iterable[str | ModelCapability] | None,
    field_name: str,
) -> frozenset[str]:
    if items is None:
        return frozenset()
    if isinstance(items, (str, bytes)):
        raise ValueError(f"{field_name} 必须是能力集合或列表，不能直接传单个字符串")
    return frozenset(_normalize_cap(item) for item in items)


def _clean_optional_pos_int(
    value: Any,
    field_name: str,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field_name} 必须是 >= 1 的整数或 None，当前值: {value!r}")
    return value


def _require_bool(
    raw: dict[str, Any],
    key: str,
    default: bool,
) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"模型能力字段 {key} 必须是布尔值，当前值: {value!r}")
    return value


class UnknownModelCapabilitiesError(ValueError):
    """严格模式下查询到未登记能力档案的模型时抛出。"""


@dataclass(frozen=True)
class CompatibilityIssue:
    """单条兼容性检查问题（error 阻断，warning 仅提示）。"""

    role: str          # "primary" | "fallback"
    model: str
    code: str          # "unknown_model" | "missing_capability" | "context_window_too_small" | "missing_preferred_capability"
    severity: str      # "error" | "warning"
    message: str
    detail: str = ""

    def to_record(self) -> dict[str, str]:
        return {
            "role": self.role,
            "model": self.model,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "detail": self.detail,
        }


class ModelCapabilityError(ValueError):
    """主模型或备用模型不满足任务能力契约时抛出的结构化异常。"""

    def __init__(
        self,
        issues: Iterable[CompatibilityIssue],
        *,
        primary_model: str,
        fallback_model: str | None = None,
    ) -> None:
        self.issues: tuple[CompatibilityIssue, ...] = tuple(issues)
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        error_msgs = [
            f"[{item.role}:{item.model}] {item.message}"
            for item in self.issues
            if item.severity == "error"
        ]
        summary = "; ".join(error_msgs) or "模型能力不兼容"
        super().__init__(f"模型能力校验失败: {summary}")


@dataclass(frozen=True)
class ModelProfile:
    """单个模型（或前缀族）的不可变能力档案。"""

    model: str
    provider: str = "openai-compatible"
    streaming: bool = True
    tool_calling: bool = True
    structured_output: bool = False
    reasoning: bool = False
    system_prompt: bool = True
    json_mode: bool = False
    max_context_tokens: int | None = None
    max_output_tokens: int | None = None
    extra_capabilities: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("model 必须是非空字符串")
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError("provider 必须是非空字符串")
        object.__setattr__(self, "model", self.model.strip())
        object.__setattr__(self, "provider", self.provider.strip())
        object.__setattr__(
            self,
            "max_context_tokens",
            _clean_optional_pos_int(
                self.max_context_tokens,
                "max_context_tokens",
            ),
        )
        object.__setattr__(
            self,
            "max_output_tokens",
            _clean_optional_pos_int(
                self.max_output_tokens,
                "max_output_tokens",
            ),
        )
        object.__setattr__(
            self,
            "extra_capabilities",
            _clean_cap_set(
                self.extra_capabilities,
                "extra_capabilities",
            ),
        )

    @property
    def capabilities(self) -> frozenset[str]:
        """返回该模型支持的全部能力名称集合。"""
        caps: set[str] = set(self.extra_capabilities)
        if self.streaming:
            caps.add(ModelCapability.STREAMING.value)
        if self.tool_calling:
            caps.add(ModelCapability.TOOL_CALLING.value)
        if self.structured_output:
            caps.add(ModelCapability.STRUCTURED_OUTPUT.value)
        if self.reasoning:
            caps.add(ModelCapability.REASONING.value)
        if self.system_prompt:
            caps.add(ModelCapability.SYSTEM_PROMPT.value)
        if self.json_mode:
            caps.add(ModelCapability.JSON_MODE.value)
        return frozenset(caps)

    def supports(self, capability: str | ModelCapability) -> bool:
        return _normalize_cap(capability) in self.capabilities

    def to_record(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "provider": self.provider,
            "streaming": self.streaming,
            "tool_calling": self.tool_calling,
            "structured_output": self.structured_output,
            "reasoning": self.reasoning,
            "system_prompt": self.system_prompt,
            "json_mode": self.json_mode,
            "max_context_tokens": self.max_context_tokens,
            "max_output_tokens": self.max_output_tokens,
            "extra_capabilities": sorted(self.extra_capabilities),
        }

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> ModelProfile:
        if not isinstance(raw, dict):
            raise ValueError("ModelProfile 记录必须是字典对象")
        return cls(
            model=raw.get("model", ""),
            provider=raw.get("provider", "openai-compatible"),
            streaming=_require_bool(raw, "streaming", True),
            tool_calling=_require_bool(raw, "tool_calling", True),
            structured_output=_require_bool(raw, "structured_output", False),
            reasoning=_require_bool(raw, "reasoning", False),
            system_prompt=_require_bool(raw, "system_prompt", True),
            json_mode=_require_bool(raw, "json_mode", False),
            max_context_tokens=raw.get("max_context_tokens"),
            max_output_tokens=raw.get("max_output_tokens"),
            extra_capabilities=raw.get("extra_capabilities") or (),
        )


@dataclass(frozen=True)
class CapabilityRequirements:
    """Agent 或单次请求对模型的能力需求声明。"""

    required: frozenset[str] = field(default_factory=frozenset)
    preferred: frozenset[str] = field(default_factory=frozenset)
    min_context_tokens: int | None = None
    require_fallback_parity: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "required",
            _clean_cap_set(
                self.required,
                "required",
            ),
        )
        object.__setattr__(
            self,
            "preferred",
            _clean_cap_set(
                self.preferred,
                "preferred",
            ),
        )
        object.__setattr__(
            self,
            "min_context_tokens",
            _clean_optional_pos_int(
                self.min_context_tokens,
                "min_context_tokens",
            ),
        )
        if not isinstance(self.require_fallback_parity, bool):
            raise ValueError("require_fallback_parity 必须是布尔值")

    @classmethod
    def from_agent_spec(
        cls,
        spec: Any,
        *,
        min_context_tokens: int | None = None,
        has_tools: bool | None = None,
        require_streaming: bool = True,
        preferred: Iterable[str | ModelCapability] | None = None,
        require_fallback_parity: bool = True,
    ) -> CapabilityRequirements:
        """从 AgentSpec 自动推导能力需求（鸭子类型读取，避免循环导入）。"""
        required: set[str] = set(
            _clean_cap_set(
                getattr(spec, "required_capabilities", ()),
                "required_capabilities",
            )
        )
        if require_streaming:
            required.add(ModelCapability.STREAMING.value)
        if getattr(spec, "system_prompt", None):
            required.add(ModelCapability.SYSTEM_PROMPT.value)
        if getattr(spec, "output_schema", None) is not None:
            required.add(ModelCapability.STRUCTURED_OUTPUT.value)

        allowed_tools = getattr(spec, "allowed_tools", None)
        denied_tools = set(getattr(spec, "denied_tools", ()) or ())
        if has_tools is True:
            required.add(ModelCapability.TOOL_CALLING.value)
        elif has_tools is None and allowed_tools is not None:
            if set(allowed_tools) - denied_tools:
                required.add(ModelCapability.TOOL_CALLING.value)

        return cls(
            required=frozenset(required),
            preferred=_clean_cap_set(
                preferred,
                "preferred",
            ),
            min_context_tokens=min_context_tokens,
            require_fallback_parity=require_fallback_parity,
        )


@dataclass(frozen=True)
class CompatibilityReport:
    """主备模型组合校验报告。"""

    compatible: bool
    primary_model: str
    fallback_model: str | None
    primary_profile: ModelProfile | None
    fallback_profile: ModelProfile | None
    requirements: CapabilityRequirements
    issues: tuple[CompatibilityIssue, ...] = ()

    @property
    def errors(self) -> list[CompatibilityIssue]:
        return [item for item in self.issues if item.severity == "error"]

    @property
    def warnings(self) -> list[CompatibilityIssue]:
        return [item for item in self.issues if item.severity == "warning"]

    def raise_for_incompatible(self) -> None:
        if not self.compatible:
            raise ModelCapabilityError(
                self.issues,
                primary_model=self.primary_model,
                fallback_model=self.fallback_model,
            )

    def to_record(self) -> dict[str, Any]:
        return {
            "compatible": self.compatible,
            "primary_model": self.primary_model,
            "fallback_model": self.fallback_model,
            "required_capabilities": sorted(self.requirements.required),
            "preferred_capabilities": sorted(self.requirements.preferred),
            "min_context_tokens": self.requirements.min_context_tokens,
            "issues": [item.to_record() for item in self.issues],
        }


class ModelCapabilityRegistry:
    """模型能力注册表：支持精确匹配与最长前缀匹配。"""

    def __init__(self) -> None:
        self._exact: dict[str, ModelProfile] = {}
        self._prefixes: dict[str, ModelProfile] = {}

    def register(self, profile: ModelProfile) -> ModelProfile:
        self._exact[profile.model] = profile
        return profile

    def register_prefix(
        self,
        prefix: str,
        profile: ModelProfile,
    ) -> ModelProfile:
        cleaned = prefix.strip()
        if not cleaned:
            raise ValueError("模型前缀 prefix 不能为空")
        self._prefixes[cleaned] = profile
        return profile

    def resolve(self, model: str) -> ModelProfile | None:
        if not isinstance(model, str) or not model.strip():
            return None
        name = model.strip()
        if name in self._exact:
            return self._exact[name]
        for prefix in sorted(
            self._prefixes,
            key=len,
            reverse=True,
        ):
            if name.startswith(prefix):
                return self._prefixes[prefix]
        return None

    def require(self, model: str) -> ModelProfile:
        profile = self.resolve(model)
        if profile is None:
            raise UnknownModelCapabilitiesError(
                f"未登记模型能力档案: {model!r}"
            )
        return profile

    def check_model(
        self,
        model: str,
        requirements: CapabilityRequirements,
        *,
        role: str = "primary",
        allow_unknown: bool = False,
        enforce_required: bool = True,
    ) -> tuple[ModelProfile | None, list[CompatibilityIssue]]:
        issues: list[CompatibilityIssue] = []
        profile = self.resolve(model)
        if profile is None:
            issues.append(
                CompatibilityIssue(
                    role=role,
                    model=model,
                    code="unknown_model",
                    severity="warning" if allow_unknown else "error",
                    message=f"未登记模型 '{model}' 的能力档案，无法确认兼容性",
                )
            )
            return None, issues

        if enforce_required:
            missing_req = sorted(requirements.required - profile.capabilities)
            for cap in missing_req:
                issues.append(
                    CompatibilityIssue(
                        role=role,
                        model=model,
                        code="missing_capability",
                        severity="error",
                        message=f"缺少必需能力 '{cap}'",
                        detail=cap,
                    )
                )
            if (
                requirements.min_context_tokens is not None
                and profile.max_context_tokens is not None
                and profile.max_context_tokens < requirements.min_context_tokens
            ):
                issues.append(
                    CompatibilityIssue(
                        role=role,
                        model=model,
                        code="context_window_too_small",
                        severity="error",
                        message=(
                            f"上下文窗口 {profile.max_context_tokens} "
                            f"小于需求 {requirements.min_context_tokens}"
                        ),
                        detail=f"{profile.max_context_tokens}<{requirements.min_context_tokens}",
                    )
                )

        missing_pref = sorted(requirements.preferred - profile.capabilities)
        for cap in missing_pref:
            issues.append(
                CompatibilityIssue(
                    role=role,
                    model=model,
                    code="missing_preferred_capability",
                    severity="warning",
                    message=f"缺少期望能力 '{cap}'（不阻断）",
                    detail=cap,
                )
            )
        return profile, issues

    def check_pair(
        self,
        primary_model: str,
        requirements: CapabilityRequirements,
        *,
        fallback_model: str | None = None,
        allow_unknown: bool = False,
    ) -> CompatibilityReport:
        primary_name = (primary_model or "").strip()
        fallback_name = (fallback_model or "").strip() or None
        if fallback_name == primary_name:
            fallback_name = None

        primary_profile, issues = self.check_model(
            primary_name,
            requirements,
            role="primary",
            allow_unknown=allow_unknown,
            enforce_required=True,
        )
        fallback_profile: ModelProfile | None = None
        if fallback_name is not None:
            fallback_profile, fb_issues = self.check_model(
                fallback_name,
                requirements,
                role="fallback",
                allow_unknown=allow_unknown,
                enforce_required=requirements.require_fallback_parity,
            )
            issues.extend(fb_issues)

        compatible = not any(item.severity == "error" for item in issues)
        return CompatibilityReport(
            compatible=compatible,
            primary_model=primary_name,
            fallback_model=fallback_name,
            primary_profile=primary_profile,
            fallback_profile=fallback_profile,
            requirements=requirements,
            issues=tuple(issues),
        )

    def validate_pair(
        self,
        primary_model: str,
        requirements: CapabilityRequirements,
        *,
        fallback_model: str | None = None,
        allow_unknown: bool = False,
    ) -> CompatibilityReport:
        report = self.check_pair(
            primary_model,
            requirements,
            fallback_model=fallback_model,
            allow_unknown=allow_unknown,
        )
        report.raise_for_incompatible()
        return report


def default_capability_registry() -> ModelCapabilityRegistry:
    """构建预置常见 OpenAI 兼容模型能力档案的默认注册表。"""
    reg = ModelCapabilityRegistry()
    ds_chat = ModelProfile(
        model="deepseek-chat",
        provider="deepseek",
        streaming=True,
        tool_calling=True,
        structured_output=True,
        reasoning=False,
        system_prompt=True,
        json_mode=True,
        max_context_tokens=65536,
        max_output_tokens=8192,
    )
    ds_reasoner = ModelProfile(
        model="deepseek-reasoner",
        provider="deepseek",
        streaming=True,
        tool_calling=True,
        structured_output=False,
        reasoning=True,
        system_prompt=True,
        json_mode=True,
        max_context_tokens=65536,
        max_output_tokens=8192,
    )
    gpt_4o = ModelProfile(
        model="gpt-4o",
        provider="openai",
        streaming=True,
        tool_calling=True,
        structured_output=True,
        reasoning=False,
        system_prompt=True,
        json_mode=True,
        max_context_tokens=128000,
        max_output_tokens=16384,
    )
    gpt_4o_mini = ModelProfile(
        model="gpt-4o-mini",
        provider="openai",
        streaming=True,
        tool_calling=True,
        structured_output=True,
        reasoning=False,
        system_prompt=True,
        json_mode=True,
        max_context_tokens=128000,
        max_output_tokens=16384,
    )
    qwen_plus = ModelProfile(
        model="qwen-plus",
        provider="dashscope",
        streaming=True,
        tool_calling=True,
        structured_output=True,
        reasoning=False,
        system_prompt=True,
        json_mode=True,
        max_context_tokens=131072,
        max_output_tokens=8192,
    )
    for profile in (ds_chat, ds_reasoner, gpt_4o, gpt_4o_mini, qwen_plus):
        reg.register(profile)
    reg.register_prefix("gpt-4o-", gpt_4o)
    reg.register_prefix("gpt-4o-mini-", gpt_4o_mini)
    reg.register_prefix("qwen-plus-", qwen_plus)
    return reg