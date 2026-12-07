"""声明式工具基础模型：风险分级、执行上下文、输出契约、权限声明与 OpenAI Schema 转换。"""
from __future__ import annotations

import inspect
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, get_type_hints

from pydantic import BaseModel, ConfigDict, create_model

if TYPE_CHECKING:
    from agent.memory.long_term import LongTermMemory
    from agent.tools.receipts import ActionReconciler


def _to_frozenset(items: Iterable[str] | None) -> frozenset[str]:
    if not items:
        return frozenset()
    return frozenset(
        str(item).strip()
        for item in items
        if str(item).strip()
    )


class RiskLevel(str, Enum):
    READ_ONLY = "READ_ONLY"   # 只读，可自动执行
    WRITE = "WRITE"           # 有副作用但可控，可自动执行
    HIGH_RISK = "HIGH_RISK"   # 高危，必须人工审批（Human-in-the-Loop）


@dataclass
class ToolContext:
    """执行期上下文，按需注入工具函数并参与授权判定（不会暴露给大模型）。"""

    session_id: str = "default"
    user_id: str = "default"
    workspace_dir: Any = None
    long_term: "LongTermMemory | None" = None
    extras: dict[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    tenant_id: str = "default"
    roles: frozenset[str] = field(default_factory=frozenset)
    permissions: frozenset[str] = field(default_factory=frozenset)
    invocation_source: str = "direct"
    action_key: str | None = None

    def __post_init__(self) -> None:
        self.roles = _to_frozenset(self.roles)
        self.permissions = _to_frozenset(self.permissions)


class _StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")  # 禁止模型传入未定义的额外参数


@dataclass
class ToolSpec:
    func: Callable[..., Any]
    name: str
    description: str
    args_model: type[BaseModel]
    risk_level: RiskLevel = RiskLevel.READ_ONLY
    timeout: float | None = None                 # None 表示使用执行器默认超时
    context_param: str | None = None             # 需要注入 ToolContext 的参数名
    output_model: type[BaseModel] | None = None  # 可选输出契约模型，执行后强制校验
    required_roles: frozenset[str] = field(default_factory=frozenset)
    required_permissions: frozenset[str] = field(default_factory=frozenset)
    supports_idempotency: bool = False           # 外部服务是否支持按 action_key 幂等重放
    reconciler: "ActionReconciler | None" = None # 状态未知/中断恢复时的外部结果核对器

    @property
    def is_async(self) -> bool:
        return inspect.iscoroutinefunction(self.func)

    def to_openai_schema(self) -> dict[str, Any]:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)                # 去掉 Pydantic 自动生成的冗余 title，节省 Token
        for prop in schema.get("properties", {}).values():
            prop.pop("title", None)
        schema.setdefault("properties", {})
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }

    def to_output_schema(self) -> dict[str, Any] | None:
        """若工具声明了 output_model，导出其 JSON Schema 供文档、校验与编排使用。"""
        if self.output_model is None:
            return None
        return self.output_model.model_json_schema()


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def tool(
        self,
        name: str | None = None,
        description: str | None = None,
        risk_level: RiskLevel | str = RiskLevel.READ_ONLY,
        timeout: float | None = None,
        output_model: type[BaseModel] | None = None,
        required_roles: Iterable[str] | None = None,
        required_permissions: Iterable[str] | None = None,
        supports_idempotency: bool = False,
        reconciler: "ActionReconciler | None" = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self.add(
                func,
                name=name,
                description=description,
                risk_level=risk_level,
                timeout=timeout,
                output_model=output_model,
                required_roles=required_roles,
                required_permissions=required_permissions,
                supports_idempotency=supports_idempotency,
                reconciler=reconciler,
            )
            return func

        return decorator

    def add(
        self,
        func: Callable[..., Any],
        name: str | None = None,
        description: str | None = None,
        risk_level: RiskLevel | str = RiskLevel.READ_ONLY,
        timeout: float | None = None,
        output_model: type[BaseModel] | None = None,
        required_roles: Iterable[str] | None = None,
        required_permissions: Iterable[str] | None = None,
        supports_idempotency: bool = False,
        reconciler: "ActionReconciler | None" = None,
    ) -> ToolSpec:
        tool_name = name or func.__name__
        if tool_name in self._tools:
            raise ValueError(f"工具 {tool_name!r} 重复注册")
        tool_desc = (description or inspect.getdoc(func) or "").strip()
        if not tool_desc:
            raise ValueError(f"工具 {tool_name!r} 缺少描述（docstring 或 description 参数）")
        if output_model is not None and not (
            isinstance(output_model, type) and issubclass(output_model, BaseModel)
        ):
            raise TypeError("output_model 必须是 Pydantic BaseModel 子类或 None")

        hints = get_type_hints(
            func,
            include_extras=True,
        )
        fields: dict[str, Any] = {}
        context_param: str | None = None
        for param_name, param in inspect.signature(func).parameters.items():
            annotation = hints.get(param_name, str)
            if annotation is ToolContext:
                context_param = param_name       # 标记上下文注入参数，不放进模型 Schema
                continue
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                raise ValueError(f"工具 {tool_name!r} 不支持 *args/**kwargs 参数")
            default = (
                Ellipsis
                if param.default is inspect.Parameter.empty
                else param.default
            )
            fields[param_name] = (annotation, default)

        args_model = create_model(
            f"{tool_name}_Args",
            __base__=_StrictArgs,
            **fields,
        )
        spec = ToolSpec(
            func=func,
            name=tool_name,
            description=tool_desc,
            args_model=args_model,
            risk_level=RiskLevel(risk_level),
            timeout=timeout,
            context_param=context_param,
            output_model=output_model,
            required_roles=_to_frozenset(required_roles),
            required_permissions=_to_frozenset(required_permissions),
            supports_idempotency=supports_idempotency,
            reconciler=reconciler,
        )
        self._tools[tool_name] = spec
        return spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def openai_schemas(self, allowed: set[str] | None = None) -> list[dict[str, Any]]:
        """allowed 用于按角色/场景动态裁剪可见工具（RBAC 扩展点）。"""
        return [
            spec.to_openai_schema()
            for spec in self._tools.values()
            if allowed is None or spec.name in allowed
        ]