"""工具授权策略：统一约束“模型可见列表”与“执行入口（含审批恢复）”两道门禁。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

from agent.tools.base import RiskLevel, ToolContext, ToolSpec

_RISK_ORDER: dict[RiskLevel, int] = {
    RiskLevel.READ_ONLY: 0,
    RiskLevel.WRITE: 1,
    RiskLevel.HIGH_RISK: 2,
}

@dataclass(frozen=True)
class AuthorizationDecision:
    """单次工具授权判定结果。"""

    allowed: bool
    reason: str = ""
    code: str = "allowed"


class ToolPolicy(Protocol):
    """工具授权策略协议：可见性过滤与执行入口必须复用同一个 authorize() 方法。"""

    def authorize(
        self,
        spec: ToolSpec,
        ctx: ToolContext,
    ) -> AuthorizationDecision:
        """判定当前上下文 ctx 是否有权可见并执行工具 spec。"""


class AllowAllToolPolicy:
    """默认放行策略：保持 V1.0 既有调用与测试零改动兼容。"""

    def authorize(
        self,
        spec: ToolSpec,
        ctx: ToolContext,
    ) -> AuthorizationDecision:
        return AuthorizationDecision(allowed=True)

@dataclass
class RuleBasedToolPolicy:
    """基于黑白名单、风险上限、角色/权限点与动态钩子的通用授权策略。"""

    allowed_tools: set[str] | None = None
    denied_tools: set[str] = field(default_factory=set)
    max_risk_level: RiskLevel | None = None
    required_roles_by_tool: dict[str, set[str]] = field(default_factory=dict)
    required_permissions_by_tool: dict[str, set[str]] = field(default_factory=dict)
    custom_checker: Callable[[ToolSpec, ToolContext], AuthorizationDecision | None] | None = None

    def authorize(
        self,
        spec: ToolSpec,
        ctx: ToolContext,
    ) -> AuthorizationDecision:
        if spec.name in self.denied_tools:
            return AuthorizationDecision(
                allowed=False,
                code="denied_tool",
                reason=f"工具 '{spec.name}' 已被策略明确禁用",
            )
        if self.allowed_tools is not None and spec.name not in self.allowed_tools:
            return AuthorizationDecision(
                allowed=False,
                code="not_in_allowlist",
                reason=f"工具 '{spec.name}' 不在当前允许名单中",
            )
        if self.max_risk_level is not None:
            if _RISK_ORDER[spec.risk_level] > _RISK_ORDER[self.max_risk_level]:
                return AuthorizationDecision(
                    allowed=False,
                    code="risk_not_allowed",
                    reason=(
                        f"工具 '{spec.name}' 风险等级为 {spec.risk_level.value}，"
                        f"超出允许上限 {self.max_risk_level.value}"
                    ),
                )

        required_roles = set(spec.required_roles) | set(
            self.required_roles_by_tool.get(
                spec.name,
                (),
            )
        )
        if required_roles and not (required_roles & set(ctx.roles)):
            return AuthorizationDecision(
                allowed=False,
                code="missing_role",
                reason=f"执行 '{spec.name}' 需要以下任一角色: {sorted(required_roles)}",
            )

        required_permissions = set(spec.required_permissions) | set(
            self.required_permissions_by_tool.get(
                spec.name,
                (),
            )
        )
        missing_perms = sorted(required_permissions - set(ctx.permissions))
        if missing_perms:
            return AuthorizationDecision(
                allowed=False,
                code="missing_permission",
                reason=f"执行 '{spec.name}' 缺少必要权限: {missing_perms}",
            )

        if self.custom_checker is not None:
            custom_decision = self.custom_checker(
                spec,
                ctx,
            )
            if custom_decision is not None:
                return custom_decision

        return AuthorizationDecision(allowed=True)