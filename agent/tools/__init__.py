"""声明式安全工具包：统一导出注册表、执行器、结构化结果契约、回执防重与默认工具集。"""
from agent.tools.base import (
    RiskLevel,
    ToolContext,
    ToolRegistry,
    ToolSpec,
)
from agent.tools.builtin import (
    register_builtin_tools,
    safe_eval,
)
from agent.tools.contracts import (
    ToolErrorCategory,
    ToolErrorDetail,
    ToolOutputEnvelope,
    ToolResult,
    ToolResultStatus,
    summarize_tool_results_for_task,
    validate_tool_output,
)
from agent.tools.executor import ToolExecutor
from agent.tools.policy import (
    AllowAllToolPolicy,
    AuthorizationDecision,
    RuleBasedToolPolicy,
    ToolPolicy,
)
from agent.tools.receipts import (
    ActionKeyConflictError,
    ActionReceipt,
    ActionReceiptCorruptedError,
    ActionReceiptError,
    ActionReceiptStatus,
    ActionReceiptStore,
    ActionReconciler,
    InMemoryActionReceiptStore,
    InvalidActionKeyError,
    JsonFileActionReceiptStore,
    ReconcileResult,
    build_action_key,
    compute_args_digest,
    reconcile_receipt,
    validate_action_key,
)


def default_registry() -> ToolRegistry:
    """创建一个已注册全部内置工具的注册表。"""
    return register_builtin_tools(ToolRegistry())


__all__ = [
    "RiskLevel",
    "ToolContext",
    "ToolRegistry",
    "ToolSpec",
    "ToolExecutor",
    "ToolResult",
    "ToolResultStatus",
    "ToolErrorCategory",
    "ToolErrorDetail",
    "ToolOutputEnvelope",
    "validate_tool_output",
    "summarize_tool_results_for_task",
    "default_registry",
    "register_builtin_tools",
    "safe_eval",
    "AuthorizationDecision",
    "ToolPolicy",
    "AllowAllToolPolicy",
    "RuleBasedToolPolicy",
    "ActionKeyConflictError",
    "ActionReceipt",
    "ActionReceiptCorruptedError",
    "ActionReceiptError",
    "ActionReceiptStatus",
    "ActionReceiptStore",
    "ActionReconciler",
    "InMemoryActionReceiptStore",
    "InvalidActionKeyError",
    "JsonFileActionReceiptStore",
    "ReconcileResult",
    "build_action_key",
    "compute_args_digest",
    "reconcile_receipt",
    "validate_action_key",
]
