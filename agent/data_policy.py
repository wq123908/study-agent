"""数据发送策略：统一约束主模型、备用模型、工具与评测的外发字段、接收方与用途。"""
from __future__ import annotations

import copy
import fnmatch
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

class DataPurpose(str, Enum):
    """外发数据用途分类。"""

    GENERATION = "generation"
    FALLBACK = "fallback"
    SUMMARY = "summary"
    TOOL_CALL = "tool_call"
    EVALUATION = "evaluation"


class PolicyAction(str, Enum):
    """命中数据发送规则后的处置动作。"""

    ALLOW = "allow"
    REDACT = "redact"
    DROP = "drop"
    BLOCK = "block"


class DataPolicyViolationError(PermissionError):
    """外发请求被数据发送策略拦截时抛出。"""

    def __init__(
        self,
        *,
        recipient: str,
        purpose: DataPurpose,
        reason: str,
        matched_fields: list[str] | None = None,
    ) -> None:
        self.recipient = recipient
        self.purpose = purpose
        self.reason = reason
        self.matched_fields = list(matched_fields or [])
        super().__init__(
            f"数据发送被策略拦截(recipient={recipient}, purpose={purpose.value}): {reason}"
        )

@dataclass(frozen=True)
class EgressContext:
    """一次外发请求的接收方与用途元信息。"""

    recipient: str
    purpose: DataPurpose
    tenant_id: str = "default"
    user_id: str = "default"


@dataclass
class EgressDecision:
    """数据发送策略审查回执（含脱敏后的安全深拷贝载荷）。"""

    allowed: bool
    payload: Any
    action: PolicyAction = PolicyAction.ALLOW
    redacted_fields: list[str] = field(default_factory=list)
    blocked_reason: str = ""

@dataclass(frozen=True)
class EgressRule:
    """单条外发规则：支持接收方通配、用途过滤、字段黑白名单与文本正则脱敏/拦截。"""

    name: str
    recipients: tuple[str, ...] = ()
    purposes: tuple[DataPurpose, ...] = ()
    allow_recipient: bool = True
    allowed_fields: tuple[str, ...] = ()
    blocked_fields: tuple[str, ...] = ()
    text_patterns: tuple[tuple[str, str], ...] = ()
    action: PolicyAction = PolicyAction.REDACT
    replacement: str = "[REDACTED]"

    def matches(self, context: EgressContext) -> bool:
        if self.purposes and context.purpose not in self.purposes:
            return False
        if not self.recipients:
            return True
        return any(
            fnmatch.fnmatchcase(
                context.recipient,
                pattern,
            )
            for pattern in self.recipients
        )

class DataEgressPolicy(Protocol):
    """统一外发策略协议（主模型、备模型、工具、评测共用）。"""

    def inspect(
        self,
        payload: Any,
        context: EgressContext,
    ) -> EgressDecision:
        """审查并返回清洗后的决策结果，不原地修改输入 payload。"""

    def enforce(
        self,
        payload: Any,
        context: EgressContext,
    ) -> EgressDecision:
        """审查并在被拦截时抛出 DataPolicyViolationError。"""


class AllowAllDataPolicy:
    """默认放行策略：仅返回深拷贝，保持既有行为向后兼容。"""

    def inspect(
        self,
        payload: Any,
        context: EgressContext,
    ) -> EgressDecision:
        return EgressDecision(
            allowed=True,
            payload=copy.deepcopy(payload),
            action=PolicyAction.ALLOW,
        )

    def enforce(
        self,
        payload: Any,
        context: EgressContext,
    ) -> EgressDecision:
        return self.inspect(
            payload,
            context,
        )

class RuleBasedDataPolicy:
    """基于规则列表的数据发送策略：支持接收方禁用、字段黑白名单与正则脱敏/拦截。"""

    def __init__(
        self,
        rules: list[EgressRule] | tuple[EgressRule, ...] = (),
    ) -> None:
        self.rules = tuple(rules)
        self._compiled: list[list[tuple[str, re.Pattern[str]]]] = [
            [(label, re.compile(pat)) for label, pat in rule.text_patterns]
            for rule in self.rules
        ]

    @classmethod
    def default_safe(cls) -> RuleBasedDataPolicy:
        """内置通用安全规则：自动脱敏密钥、密码、手机号与身份证号。"""
        return cls(
            rules=[
                EgressRule(
                    name="default_redact_sensitive",
                    blocked_fields=(
                        "api_key",
                        "password",
                        "secret",
                        "token",
                        "id_card",
                        "phone",
                    ),
                    text_patterns=(
                        ("api_key", r"sk-[A-Za-z0-9_\-]{8,}"),
                        ("phone", r"(?<!\d)1[3-9]\d{9}(?!\d)"),
                        ("id_card", r"(?<!\d)\d{17}[\dXx](?!\d)"),
                    ),
                    action=PolicyAction.REDACT,
                )
            ]
        )

    def inspect(
        self,
        payload: Any,
        context: EgressContext,
    ) -> EgressDecision:
        working = copy.deepcopy(payload)
        hits: list[str] = []
        used_action = PolicyAction.ALLOW

        for idx, rule in enumerate(self.rules):
            if not rule.matches(context):
                continue
            if not rule.allow_recipient:
                return EgressDecision(
                    allowed=False,
                    payload=None,
                    action=PolicyAction.BLOCK,
                    blocked_reason=(
                        f"规则 '{rule.name}' 禁止向 {context.recipient} "
                        f"发送({context.purpose.value})"
                    ),
                )
            allowed_set = {f.lower() for f in rule.allowed_fields}
            blocked_set = {f.lower() for f in rule.blocked_fields}
            patterns = self._compiled[idx]
            working, blocked_msg, rule_hits = self._apply_rule(
                working,
                rule=rule,
                allowed_set=allowed_set,
                blocked_set=blocked_set,
                patterns=patterns,
                path="",
            )
            hits.extend(rule_hits)
            if blocked_msg is not None:
                return EgressDecision(
                    allowed=False,
                    payload=None,
                    action=PolicyAction.BLOCK,
                    redacted_fields=hits,
                    blocked_reason=blocked_msg,
                )
            if rule_hits:
                used_action = rule.action

        return EgressDecision(
            allowed=True,
            payload=working,
            action=used_action,
            redacted_fields=hits,
        )

    def _apply_rule(
        self,
        node: Any,
        *,
        rule: EgressRule,
        allowed_set: set[str],
        blocked_set: set[str],
        patterns: list[tuple[str, re.Pattern[str]]],
        path: str,
    ) -> tuple[Any, str | None, list[str]]:
        hits: list[str] = []
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for key, val in node.items():
                key_str = str(key)
                key_low = key_str.lower()
                cur_path = f"{path}.{key_str}" if path else key_str
                forbidden = (key_low in blocked_set) or (
                    bool(allowed_set) and key_low not in allowed_set
                )
                if forbidden:
                    hits.append(cur_path)
                    if rule.action is PolicyAction.BLOCK:
                        return None, f"规则 '{rule.name}' 禁止外发字段 '{cur_path}'", hits
                    if rule.action is PolicyAction.DROP:
                        continue
                    out[key] = rule.replacement
                    continue
                new_val, err, sub_hits = self._apply_rule(
                    val,
                    rule=rule,
                    allowed_set=allowed_set,
                    blocked_set=blocked_set,
                    patterns=patterns,
                    path=cur_path,
                )
                hits.extend(sub_hits)
                if err is not None:
                    return None, err, hits
                out[key] = new_val
            return out, None, hits

        if isinstance(node, list):
            items: list[Any] = []
            for idx, item in enumerate(node):
                cur_path = f"{path}[{idx}]"
                new_item, err, sub_hits = self._apply_rule(
                    item,
                    rule=rule,
                    allowed_set=allowed_set,
                    blocked_set=blocked_set,
                    patterns=patterns,
                    path=cur_path,
                )
                hits.extend(sub_hits)
                if err is not None:
                    return None, err, hits
                items.append(new_item)
            return items, None, hits

        if isinstance(node, str) and patterns:
            text = node
            for label, regex in patterns:
                if regex.search(text):
                    tag = f"{path}:{label}" if path else label
                    hits.append(tag)
                    if rule.action is PolicyAction.BLOCK:
                        return None, f"规则 '{rule.name}' 命中禁止外发的敏感文本({tag})", hits
                    text = regex.sub(
                        rule.replacement,
                        text,
                    )
            return text, None, hits

        return node, None, hits

    def enforce(
        self,
        payload: Any,
        context: EgressContext,
    ) -> EgressDecision:
        decision = self.inspect(
            payload,
            context,
        )
        if not decision.allowed:
            raise DataPolicyViolationError(
                recipient=context.recipient,
                purpose=context.purpose,
                reason=decision.blocked_reason,
                matched_fields=decision.redacted_fields,
            )
        return decision