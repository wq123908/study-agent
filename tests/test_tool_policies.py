"""阶段 15（15.1–15.6）工具结果与执行策略综合离线回归测试。"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from pydantic import BaseModel

from agent.config import Config
from agent.data_policy import (
    DataPolicyViolationError,
    DataPurpose,
    EgressContext,
    EgressRule,
    PolicyAction,
    RuleBasedDataPolicy,
)
from agent.engine.core import collect
from agent.execution_policy import (
    RetryPolicy,
    RunBudget,
    TransientToolError,
)
from agent.factory import build_agent
from agent.llm.provider import AsyncLLM
from agent.message import ToolCallItem
from agent.observability.tracer import InMemoryTraceExporter
from agent.result import TaskOutcome
from agent.run_control import (
    CancellationToken,
    RunCancelledError,
    RunDeadlineExceededError,
)
from agent.run_state import RunPhase
from agent.tools import (
    ActionReceiptStatus,
    JsonFileActionReceiptStore,
    ReconcileResult,
    RiskLevel,
    RuleBasedToolPolicy,
    ToolContext,
    ToolErrorCategory,
    ToolExecutor,
    ToolOutputEnvelope,
    ToolRegistry,
    ToolResultStatus,
    default_registry,
    summarize_tool_results_for_task,
)
from tests.conftest import ScriptedLLM, tool_call


class _TempReading(BaseModel):
    zone: str
    celsius: float


# ================================================================== 15.1 结构化契约
async def test_invalid_arguments_and_unknown_tool_contracts():
    reg = ToolRegistry()

    def check_zone(
        zone: str,
        limit: int,
    ) -> str:
        return f"{zone}:{limit}"

    reg.add(
        check_zone,
        name="check_zone",
        description="查询温区",
        risk_level=RiskLevel.READ_ONLY,
    )
    executor = ToolExecutor(reg)

    unknown = await executor.execute_one(
        ToolCallItem(
            id="u1",
            name="ghost_tool",
            arguments="{}",
        )
    )
    bad_json = await executor.execute_one(
        ToolCallItem(
            id="b1",
            name="check_zone",
            arguments="{not-json",
        )
    )
    extra_arg = await executor.execute_one(
        ToolCallItem(
            id="e1",
            name="check_zone",
            arguments=json.dumps({"zone": "A1", "limit": 4, "extra": True}),
        )
    )

    assert unknown.status is ToolResultStatus.FAILED
    assert unknown.error is not None
    assert unknown.error.category is ToolErrorCategory.UNKNOWN_TOOL
    assert unknown.error.retryable is False

    assert bad_json.status is ToolResultStatus.FAILED
    assert bad_json.error is not None
    assert bad_json.error.category is ToolErrorCategory.INVALID_ARGUMENTS

    assert extra_arg.status is ToolResultStatus.FAILED
    assert extra_arg.error is not None
    assert extra_arg.error.category is ToolErrorCategory.INVALID_ARGUMENTS


async def test_output_contract_validation_and_nan_rejection():
    reg = ToolRegistry()

    def good_temp() -> dict:
        return {"zone": "Z1", "celsius": 2.5}

    def missing_field_temp() -> dict:
        return {"zone": "Z1"}

    def nan_temp() -> dict:
        return {"zone": "Z1", "celsius": float("nan")}

    reg.add(
        good_temp,
        name="good_temp",
        description="合法温度",
        output_model=_TempReading,
    )
    reg.add(
        missing_field_temp,
        name="missing_field_temp",
        description="缺字段温度",
        output_model=_TempReading,
    )
    reg.add(
        nan_temp,
        name="nan_temp",
        description="非法NaN温度",
        output_model=_TempReading,
    )
    executor = ToolExecutor(reg)

    ok_res = await executor.execute_one(
        ToolCallItem(
            id="o1",
            name="good_temp",
            arguments="{}",
        )
    )
    miss_res = await executor.execute_one(
        ToolCallItem(
            id="o2",
            name="missing_field_temp",
            arguments="{}",
        )
    )
    nan_res = await executor.execute_one(
        ToolCallItem(
            id="o3",
            name="nan_temp",
            arguments="{}",
        )
    )

    assert ok_res.status is ToolResultStatus.SUCCEEDED
    assert ok_res.ok is True
    assert ok_res.data == {"zone": "Z1", "celsius": 2.5}

    assert miss_res.status is ToolResultStatus.FAILED
    assert miss_res.error is not None
    assert miss_res.error.category is ToolErrorCategory.INVALID_OUTPUT

    assert nan_res.status is ToolResultStatus.FAILED
    assert nan_res.error is not None
    assert nan_res.error.category is ToolErrorCategory.INVALID_OUTPUT


async def test_timeout_split_and_task_outcome_bridge():
    reg = ToolRegistry()

    async def slow_read() -> str:
        await asyncio.sleep(0.1)
        return "ok"

    def sync_slow_write(batch: str) -> str:
        time.sleep(0.08)
        return batch

    def explicit_unknown() -> ToolOutputEnvelope:
        return ToolOutputEnvelope(
            status=ToolResultStatus.UNKNOWN,
            text="下游未返回确认回执",
            needs_verification=True,
        )

    reg.add(
        slow_read,
        name="slow_read",
        description="慢只读",
        risk_level=RiskLevel.READ_ONLY,
        timeout=0.02,
    )
    reg.add(
        sync_slow_write,
        name="sync_slow_write",
        description="慢同步写",
        risk_level=RiskLevel.WRITE,
        timeout=0.02,
    )
    reg.add(
        explicit_unknown,
        name="explicit_unknown",
        description="显式未知",
        risk_level=RiskLevel.WRITE,
    )
    executor = ToolExecutor(reg)

    r_read = await executor.execute_one(
        ToolCallItem(
            id="t1",
            name="slow_read",
            arguments="{}",
        )
    )
    r_write = await executor.execute_one(
        ToolCallItem(
            id="t2",
            name="sync_slow_write",
            arguments=json.dumps({"batch": "B1"}),
        )
    )
    r_env = await executor.execute_one(
        ToolCallItem(
            id="t3",
            name="explicit_unknown",
            arguments="{}",
        )
    )

    assert r_read.status is ToolResultStatus.FAILED
    assert r_read.error is not None
    assert r_read.error.category is ToolErrorCategory.TIMEOUT
    assert r_read.error.retryable is True
    assert r_read.needs_verification is False

    assert r_write.status is ToolResultStatus.UNKNOWN
    assert r_write.needs_verification is True
    assert r_write.error is not None
    assert r_write.error.category is ToolErrorCategory.STATE_UNKNOWN
    assert r_write.error.retryable is False
    assert r_write.error.details["sync_thread"] is True

    summary = summarize_tool_results_for_task(
        "run_bridge",
        [r_read, r_write, r_env],
    )
    assert summary.outcome is TaskOutcome.NEEDS_VERIFICATION
    assert summary.data["unknown_tools"] == [
        "sync_slow_write",
        "explicit_unknown",
    ]


# ================================================================== 15.2 执行上下文与授权
async def test_visibility_and_direct_execution_share_policy():
    reg = ToolRegistry()
    called = {"write": 0}

    def query_stock() -> str:
        return "100"

    def adjust_temp(target: float) -> str:
        called["write"] += 1
        return f"set:{target}"

    reg.add(
        query_stock,
        name="query_stock",
        description="查库存",
        risk_level=RiskLevel.READ_ONLY,
    )
    reg.add(
        adjust_temp,
        name="adjust_temp",
        description="调温度",
        risk_level=RiskLevel.WRITE,
        required_roles={"operator"},
        required_permissions={"coldroom:write"},
    )
    policy = RuleBasedToolPolicy()
    executor = ToolExecutor(
        reg,
        policy=policy,
    )

    guest = ToolContext(
        user_id="u_guest",
        roles=frozenset({"viewer"}),
    )
    operator = ToolContext(
        user_id="u_op",
        roles=frozenset({"operator"}),
        permissions=frozenset({"coldroom:write"}),
    )

    assert executor.visible_tool_names(ctx=guest) == ["query_stock"]
    assert set(executor.visible_tool_names(ctx=operator)) == {
        "query_stock",
        "adjust_temp",
    }

    denied = await executor.execute_one(
        ToolCallItem(
            id="d1",
            name="adjust_temp",
            arguments=json.dumps({"target": 2.0}),
        ),
        ctx=guest,
    )
    assert denied.ok is False
    assert denied.error_type == "unauthorized"
    assert denied.error is not None
    assert denied.error.category is ToolErrorCategory.UNAUTHORIZED
    assert called["write"] == 0


async def test_approval_resume_rechecks_revoked_permission(config: Config):
    policy = RuleBasedToolPolicy(
        required_permissions_by_tool={
            "write_workspace_file": {"file:write"},
        }
    )
    admin_ctx = ToolContext(
        user_id="admin",
        permissions=frozenset({"file:write"}),
    )
    revoked_ctx = ToolContext(
        user_id="admin",
        permissions=frozenset(),
    )

    ag_revoked = build_agent(
        config,
        llm=ScriptedLLM(
            [
                [
                    tool_call(
                        "write_workspace_file",
                        {"filename": "blocked.md", "content": "secret"},
                        "w_rev",
                    )
                ],
                "权限已被撤回，未写入",
            ]
        ),
        registry=default_registry(),
        policy=policy,
        exporters=[],
        background_summary=False,
    )
    paused = await ag_revoked.chat(
        "s_rev",
        "写文件",
        tool_ctx=admin_ctx,
    )
    assert paused["status"] == "waiting_approval"

    resumed_denied = await collect(
        ag_revoked.resume_run(
            paused["run_id"],
            approve=True,
            tool_ctx=revoked_ctx,
        )
    )
    assert resumed_denied["tool_results"][0]["ok"] is False
    assert resumed_denied["tool_results"][0]["error_type"] == "unauthorized"
    assert not (config.workspace_dir / "blocked.md").exists()

    ag_ok = build_agent(
        config,
        llm=ScriptedLLM(
            [
                [
                    tool_call(
                        "write_workspace_file",
                        {"filename": "allowed.md", "content": "ok"},
                        "w_ok",
                    )
                ],
                "已写入",
            ]
        ),
        registry=default_registry(),
        policy=policy,
        exporters=[],
        background_summary=False,
    )
    paused2 = await ag_ok.chat(
        "s_ok",
        "写文件",
        tool_ctx=admin_ctx,
    )
    resumed_ok = await collect(
        ag_ok.resume_run(
            paused2["run_id"],
            approve=True,
            tool_ctx=admin_ctx,
        )
    )
    assert resumed_ok["status"] == "done"
    assert (config.workspace_dir / "allowed.md").read_text(encoding="utf-8") == "ok"


# ================================================================== 15.3 数据发送策略
async def test_tool_egress_redacts_and_blocks_without_mutating_input():
    reg = ToolRegistry()
    seen: list[dict] = []

    def send_sms(
        phone: str,
        note: str,
    ) -> str:
        seen.append({"phone": phone, "note": note})
        return "sent"

    def upload_vendor(payload: str) -> str:
        seen.append({"payload": payload})
        return "uploaded"

    reg.add(
        send_sms,
        name="send_sms",
        description="发通知",
        risk_level=RiskLevel.WRITE,
    )
    reg.add(
        upload_vendor,
        name="upload_vendor",
        description="外发第三方",
        risk_level=RiskLevel.WRITE,
    )

    policy = RuleBasedDataPolicy(
        rules=[
            *RuleBasedDataPolicy.default_safe().rules,
            EgressRule(
                name="block_vendor",
                recipients=("tool:upload_vendor",),
                purposes=(DataPurpose.TOOL_CALL,),
                allow_recipient=False,
                action=PolicyAction.BLOCK,
            ),
        ]
    )
    executor = ToolExecutor(
        reg,
        data_policy=policy,
    )

    r_ok = await executor.execute_one(
        ToolCallItem(
            id="e1",
            name="send_sms",
            arguments=json.dumps(
                {
                    "phone": "13800138000",
                    "note": "key=sk-abcdef123456",
                }
            ),
        )
    )
    r_blk = await executor.execute_one(
        ToolCallItem(
            id="e2",
            name="upload_vendor",
            arguments=json.dumps({"payload": "coldchain-data"}),
        )
    )

    assert r_ok.ok is True
    assert seen == [{"phone": "[REDACTED]", "note": "key=[REDACTED]"}]
    assert r_blk.ok is False
    assert r_blk.error is not None
    assert r_blk.error.category is ToolErrorCategory.DATA_POLICY_BLOCKED


async def test_llm_egress_primary_fallback_and_engine_block(config: Config):
    split_policy = RuleBasedDataPolicy(
        rules=[
            EgressRule(
                name="block_fallback",
                purposes=(DataPurpose.FALLBACK,),
                allow_recipient=False,
                action=PolicyAction.BLOCK,
            ),
            *RuleBasedDataPolicy.default_safe().rules,
        ]
    )
    raw_msgs = [{"role": "user", "content": "联系 13912345678"}]
    llm = AsyncLLM(
        Config(
            api_key="test",
            model="primary-m",
            fallback_model="fallback-m",
        ),
        client=object(),  # type: ignore[arg-type]
        data_policy=split_policy,
    )
    sanitized, hits = llm._prepare_messages(
        raw_msgs,
        model="primary-m",
        is_fallback=False,
    )
    assert sanitized[0]["content"] == "联系 [REDACTED]"
    assert raw_msgs[0]["content"] == "联系 13912345678"
    assert hits

    with pytest.raises(DataPolicyViolationError):
        llm._prepare_messages(
            raw_msgs,
            model="fallback-m",
            is_fallback=True,
        )

    strict_block = RuleBasedDataPolicy(
        rules=[
            EgressRule(
                name="block_secret",
                purposes=(DataPurpose.GENERATION,),
                text_patterns=(("secret_tag", r"TOP_SECRET"),),
                action=PolicyAction.BLOCK,
            )
        ]
    )
    ag = build_agent(
        config,
        llm=ScriptedLLM(["should-not-run"]),
        data_policy=strict_block,
        exporters=[],
        background_summary=False,
    )
    res = await ag.chat(
        "s_dp",
        "请转发 TOP_SECRET 文件",
    )
    rec = await ag.get_run(res["run_id"])
    assert res["status"] == "error"
    assert res["error"]["code"] == "data_policy_blocked"
    assert rec is not None and rec.phase is RunPhase.FAILED


def test_data_policy_evaluation_purpose_isolated():
    eval_only_block = RuleBasedDataPolicy(
        rules=[
            EgressRule(
                name="block_eval_phone",
                purposes=(DataPurpose.EVALUATION,),
                text_patterns=(("phone", r"(?<!\d)1[3-9]\d{9}(?!\d)"),),
                action=PolicyAction.BLOCK,
            )
        ]
    )
    payload = {"text": "司机电话 13700001111"}
    gen = eval_only_block.inspect(
        payload,
        EgressContext(
            recipient="llm:deepseek-chat",
            purpose=DataPurpose.GENERATION,
        ),
    )
    ev = eval_only_block.inspect(
        payload,
        EgressContext(
            recipient="eval:deepseek-chat",
            purpose=DataPurpose.EVALUATION,
        ),
    )
    assert gen.allowed is True
    assert ev.allowed is False


# ================================================================== 15.4 重试、预算和中断
async def test_read_only_retries_transient_while_write_never_retries():
    reg = ToolRegistry()
    counts = {"r": 0, "w": 0}

    async def flaky_read() -> str:
        counts["r"] += 1
        if counts["r"] < 3:
            raise TransientToolError("503")
        return "recovered"

    async def flaky_write() -> str:
        counts["w"] += 1
        raise TransientToolError("503")

    reg.add(
        flaky_read,
        name="flaky_read",
        description="抖动读",
        risk_level=RiskLevel.READ_ONLY,
    )
    reg.add(
        flaky_write,
        name="flaky_write",
        description="抖动写",
        risk_level=RiskLevel.WRITE,
    )

    executor = ToolExecutor(
        reg,
        retry_policy=RetryPolicy(
            max_retries=2,
            base_delay=0.01,
        ),
    )
    r1 = await executor.execute_one(
        ToolCallItem(
            id="r1",
            name="flaky_read",
            arguments="{}",
        )
    )
    r2 = await executor.execute_one(
        ToolCallItem(
            id="w1",
            name="flaky_write",
            arguments="{}",
        )
    )

    assert r1.ok is True and r1.content == "recovered" and counts["r"] == 3
    assert r2.ok is False and counts["w"] == 1
    assert r2.error is not None
    assert r2.error.category is ToolErrorCategory.TRANSIENT
    assert r2.error.retryable is False


async def test_cancel_interrupts_backoff_and_deadline_tightens_timeout():
    reg = ToolRegistry()

    async def always_503() -> str:
        raise TransientToolError("503")

    reg.add(
        always_503,
        name="always_503",
        description="恒抖动",
        risk_level=RiskLevel.READ_ONLY,
    )
    policy = RetryPolicy(
        max_retries=5,
        base_delay=2.0,
    )
    executor = ToolExecutor(
        reg,
        retry_policy=policy,
    )

    tok = CancellationToken("run_cancel")

    async def trigger_cancel() -> None:
        await asyncio.sleep(0.03)
        tok.request_cancel("operator_stop")

    t0 = time.perf_counter()
    asyncio.create_task(trigger_cancel())
    with pytest.raises(RunCancelledError):
        await executor.execute_one(
            ToolCallItem(
                id="c1",
                name="always_503",
                arguments="{}",
            ),
            token=tok,
        )
    assert time.perf_counter() - t0 < 0.5

    now = 1000.0
    near_tok = CancellationToken(
        "run_dl",
        deadline_at=now + 0.4,
    )
    assert policy.effective_timeout(
        5.0,
        near_tok,
        now=now,
    ) == pytest.approx(0.4)

    expired_tok = CancellationToken(
        "run_exp",
        deadline_at=now - 0.1,
    )
    with pytest.raises(RunDeadlineExceededError):
        policy.effective_timeout(
            5.0,
            expired_tok,
            now=now,
        )


async def test_budgets_and_loop_trip_produce_explicit_failed_runs(config: Config):
    reg = ToolRegistry()
    calls = {"n": 0}

    def ping(n: int) -> str:
        calls["n"] += 1
        return f"pong:{n}"

    reg.add(
        ping,
        name="ping",
        description="探活",
        risk_level=RiskLevel.READ_ONLY,
    )
    cfg = Config(
        api_key="test",
        data_dir=config.data_dir,
        max_steps=6,
    )

    ag_tok = build_agent(
        cfg,
        llm=ScriptedLLM(["hello"]),
        registry=reg,
        exporters=[],
        background_summary=False,
    )
    r_tok = await ag_tok.chat(
        "s_tok",
        "hi",
        budget=RunBudget(max_total_tokens=10),
    )
    rec_tok = await ag_tok.get_run(r_tok["run_id"])
    assert r_tok["error"]["code"] == "budget_exceeded"
    assert rec_tok is not None and rec_tok.phase is RunPhase.FAILED

    ag_tc = build_agent(
        cfg,
        llm=ScriptedLLM(
            [
                [tool_call("ping", {"n": 1}, "p1")],
                [tool_call("ping", {"n": 2}, "p2")],
                "done",
            ]
        ),
        registry=reg,
        exporters=[],
        background_summary=False,
    )
    r_tc = await ag_tc.chat(
        "s_tc",
        "hi",
        budget=RunBudget(max_tool_calls=1),
    )
    rec_tc = await ag_tc.get_run(r_tc["run_id"])
    assert r_tc["error"]["code"] == "budget_exceeded"
    assert rec_tc is not None and rec_tc.phase is RunPhase.FAILED
    assert calls["n"] == 1

    ag_llm = build_agent(
        cfg,
        llm=ScriptedLLM(
            [
                [tool_call("ping", {"n": 3}, "p3")],
                "second-llm-blocked",
            ]
        ),
        registry=reg,
        exporters=[],
        background_summary=False,
    )
    r_llm = await ag_llm.chat(
        "s_llm",
        "hi",
        budget=RunBudget(max_llm_calls=1),
    )
    rec_llm = await ag_llm.get_run(r_llm["run_id"])
    assert r_llm["error"]["code"] == "budget_exceeded"
    assert rec_llm is not None and rec_llm.phase is RunPhase.FAILED

    ag_loop = build_agent(
        cfg,
        llm=ScriptedLLM(
            [
                [tool_call("ping", {"n": 9}, "l1")],
                [tool_call("ping", {"n": 9}, "l2")],
                [tool_call("ping", {"n": 9}, "l3")],
            ]
        ),
        registry=reg,
        exporters=[],
        background_summary=False,
        default_budget=RunBudget(fail_on_loop_trip=True),
    )
    r_loop = await ag_loop.chat(
        "s_loop",
        "hi",
    )
    rec_loop = await ag_loop.get_run(r_loop["run_id"])
    assert r_loop["error"]["code"] == "loop_guard_tripped"
    assert rec_loop is not None and rec_loop.phase is RunPhase.FAILED


# ================================================================== 15.5 动作回执与防重
async def test_write_timeout_cross_restart_reconcile_preserves_once_write(
    tmp_path: Path,
):
    receipts_dir = tmp_path / "receipts"
    wms: dict = {"rows": {}, "writes": 0}

    async def wms_lock(
        batch: str,
        ctx: ToolContext,
    ) -> dict:
        wms["writes"] += 1
        wms["rows"][ctx.action_key] = {
            "batch": batch,
            "external_id": f"WMS-{batch}",
        }
        await asyncio.sleep(0.12)
        return wms["rows"][ctx.action_key]

    async def wms_reconcile(rec) -> ReconcileResult:
        row = wms["rows"].get(rec.action_key)
        if row is not None:
            return ReconcileResult(
                status=ActionReceiptStatus.SUCCEEDED,
                content=f"WMS核对已锁库:{row['external_id']}",
                data=row,
                external_id=row["external_id"],
                note="reconciled_ok",
            )
        return ReconcileResult(
            status=ActionReceiptStatus.FAILED,
            note="not_committed",
        )

    reg = ToolRegistry()
    reg.add(
        wms_lock,
        name="wms_lock",
        description="锁库",
        risk_level=RiskLevel.WRITE,
        timeout=0.02,
        supports_idempotency=True,
        reconciler=wms_reconcile,
    )
    ctx = ToolContext(
        run_id="run_wms_1",
        session_id="s1",
    )

    ex1 = ToolExecutor(
        reg,
        receipt_store=JsonFileActionReceiptStore(receipts_dir),
    )
    r1 = await ex1.execute_one(
        ToolCallItem(
            id="c1",
            name="wms_lock",
            arguments=json.dumps({"batch": "B1"}),
        ),
        ctx=ctx,
    )
    assert r1.status is ToolResultStatus.UNKNOWN
    assert r1.needs_verification is True
    assert wms["writes"] == 1

    # 模拟进程重启：全新 store 与 executor + 新 tool_call_id
    ex2 = ToolExecutor(
        reg,
        receipt_store=JsonFileActionReceiptStore(receipts_dir),
    )
    r2 = await ex2.execute_one(
        ToolCallItem(
            id="c2_new",
            name="wms_lock",
            arguments=json.dumps({"batch": "B1"}),
        ),
        ctx=ctx,
    )
    r3 = await ex2.execute_one(
        ToolCallItem(
            id="c3_dup",
            name="wms_lock",
            arguments=json.dumps({"batch": "B1"}),
        ),
        ctx=ctx,
    )
    assert r2.ok is True and r2.replayed is True and r2.action_key == r1.action_key
    assert r3.ok is True and r3.replayed is True
    assert wms["writes"] == 1

    # 在途取消：先落 UNKNOWN，再对账收敛（放宽超时，避免与 20ms 取消任务在 Windows 下发生竞态）
    lock_spec = reg.get("wms_lock")
    assert lock_spec is not None
    lock_spec.timeout = 0.5
    tok = CancellationToken("run_wms_cancel")
    ctx_c = ToolContext(
        run_id="run_wms_cancel",
        session_id="s2",
    )

    async def cancel_mid_write() -> None:
        await asyncio.sleep(0.02)
        tok.request_cancel("shutdown")

    asyncio.create_task(cancel_mid_write())
    with pytest.raises(RunCancelledError):
        await ex2.execute_one(
            ToolCallItem(
                id="cc1",
                name="wms_lock",
                arguments=json.dumps({"batch": "B2"}),
            ),
            ctx=ctx_c,
            token=tok,
        )
    reconciled = await ex2.execute_one(
        ToolCallItem(
            id="cc2",
            name="wms_lock",
            arguments=json.dumps({"batch": "B2"}),
        ),
        ctx=ctx_c,
    )
    assert reconciled.ok is True and reconciled.replayed is True
    assert wms["writes"] == 2


async def test_idempotency_gate_missing_reconciler_and_key_conflict(
    tmp_path: Path,
):
    store = JsonFileActionReceiptStore(tmp_path / "receipts")
    reg = ToolRegistry()
    state = {"idem_calls": 0}

    def fail_no_idem(x: str) -> str:
        raise RuntimeError("boom")

    def fail_then_ok_idem(x: str) -> dict:
        state["idem_calls"] += 1
        if state["idem_calls"] == 1:
            raise RuntimeError("first_fail")
        return {"external_id": f"IDEM-{x}"}

    async def blind_slow(x: str) -> str:
        await asyncio.sleep(0.1)
        return "done"

    reg.add(
        fail_no_idem,
        name="no_idem",
        description="非幂等写",
        risk_level=RiskLevel.WRITE,
        supports_idempotency=False,
    )
    reg.add(
        fail_then_ok_idem,
        name="yes_idem",
        description="幂等写",
        risk_level=RiskLevel.WRITE,
        supports_idempotency=True,
    )
    reg.add(
        blind_slow,
        name="blind_slow",
        description="无核对器写",
        risk_level=RiskLevel.WRITE,
        timeout=0.02,
    )

    executor = ToolExecutor(
        reg,
        receipt_store=store,
    )
    ctx = ToolContext(run_id="run_gate")

    f1 = await executor.execute_one(
        ToolCallItem(
            id="f1",
            name="no_idem",
            arguments=json.dumps({"x": "a"}),
        ),
        ctx=ctx,
    )
    f2 = await executor.execute_one(
        ToolCallItem(
            id="f2",
            name="no_idem",
            arguments=json.dumps({"x": "a"}),
        ),
        ctx=ctx,
    )
    assert f1.ok is False
    assert f2.ok is False and f2.error_type == "action_not_idempotent"

    i1 = await executor.execute_one(
        ToolCallItem(
            id="i1",
            name="yes_idem",
            arguments=json.dumps({"x": "b"}),
        ),
        ctx=ctx,
    )
    i2 = await executor.execute_one(
        ToolCallItem(
            id="i2",
            name="yes_idem",
            arguments=json.dumps({"x": "b"}),
        ),
        ctx=ctx,
    )
    assert i1.ok is False
    assert i2.ok is True and i2.data == {"external_id": "IDEM-b"}

    b1 = await executor.execute_one(
        ToolCallItem(
            id="b1",
            name="blind_slow",
            arguments=json.dumps({"x": "1"}),
        ),
        ctx=ctx,
    )
    b2 = await executor.execute_one(
        ToolCallItem(
            id="b2",
            name="blind_slow",
            arguments=json.dumps({"x": "1"}),
        ),
        ctx=ctx,
    )
    assert b1.status is ToolResultStatus.UNKNOWN
    assert b2.status is ToolResultStatus.UNKNOWN and b2.needs_verification is True

    conflict = await executor.execute_one(
        ToolCallItem(
            id="k2",
            name="yes_idem",
            arguments=json.dumps({"x": "OTHER"}),
        ),
        ctx=ToolContext(
            run_id="run_gate",
            action_key=i2.action_key,
        ),
    )
    assert conflict.ok is False and conflict.error_type == "action_key_conflict"


# ================================================================== 15.6 综合证据闭环
async def test_end_to_end_evidence_distinguishes_executed_rejected_and_unknown(
    config: Config,
):
    reg = ToolRegistry()
    counts = {
        "secret_admin": 0,
        "notify_partner": 0,
        "read_sensor": 0,
        "lock_batch": 0,
        "set_temp": 0,
    }

    def secret_admin(cmd: str) -> str:
        counts["secret_admin"] += 1
        return cmd

    def notify_partner(msg: str) -> str:
        counts["notify_partner"] += 1
        return msg

    async def read_sensor(zone: str) -> dict:
        counts["read_sensor"] += 1
        if counts["read_sensor"] == 1:
            raise TransientToolError("503")
        return {"zone": zone, "celsius": 2.4}

    def lock_batch(batch: str) -> dict:
        counts["lock_batch"] += 1
        return {"external_id": f"WMS-{batch}", "locked": True}

    async def set_temp(
        zone: str,
        celsius: float,
    ) -> str:
        counts["set_temp"] += 1
        await asyncio.sleep(0.08)
        return f"{zone}={celsius}"

    reg.add(
        secret_admin,
        name="secret_admin",
        description="高权操作",
        risk_level=RiskLevel.WRITE,
        required_roles={"admin"},
    )
    reg.add(
        notify_partner,
        name="notify_partner",
        description="外发伙伴",
        risk_level=RiskLevel.WRITE,
    )
    reg.add(
        read_sensor,
        name="read_sensor",
        description="读传感器",
        risk_level=RiskLevel.READ_ONLY,
        output_model=_TempReading,
    )
    reg.add(
        lock_batch,
        name="lock_batch",
        description="锁批",
        risk_level=RiskLevel.WRITE,
        supports_idempotency=True,
    )
    reg.add(
        set_temp,
        name="set_temp",
        description="调温",
        risk_level=RiskLevel.WRITE,
        timeout=0.02,
        supports_idempotency=False,
    )

    exporter = InMemoryTraceExporter()
    receipt_store = JsonFileActionReceiptStore(config.receipts_dir)
    data_policy = RuleBasedDataPolicy(
        rules=[
            EgressRule(
                name="deny_partner",
                recipients=("tool:notify_partner",),
                purposes=(DataPurpose.TOOL_CALL,),
                allow_recipient=False,
                action=PolicyAction.BLOCK,
            )
        ]
    )
    agent = build_agent(
        config,
        llm=ScriptedLLM(
            [
                [
                    tool_call("secret_admin", {"cmd": "purge"}, "c_auth"),
                    tool_call("notify_partner", {"msg": "batch-B7"}, "c_dp"),
                    tool_call("read_sensor", {"zone": "Z3"}, "c_read"),
                    tool_call("lock_batch", {"batch": "B7"}, "c_lock"),
                    tool_call("set_temp", {"zone": "Z3", "celsius": 2.0}, "c_temp"),
                ],
                "已完成排查：B7 已锁库，调温状态未知待核对，越权与外发已拦截。",
            ]
        ),
        registry=reg,
        exporters=[exporter],
        background_summary=False,
        policy=RuleBasedToolPolicy(),
        data_policy=data_policy,
        retry_policy=RetryPolicy(
            max_retries=1,
            base_delay=0.01,
        ),
        default_budget=RunBudget(
            max_tool_calls=10,
            max_llm_calls=4,
        ),
        receipt_store=receipt_store,
    )

    op_ctx = ToolContext(
        user_id="op_1",
        roles=frozenset({"operator"}),
    )
    res = await agent.chat(
        "s_audit",
        "处置 Z3 告警",
        tool_ctx=op_ctx,
    )
    assert res["status"] == "done"

    # 1. 调用计数证据：被拒绝动作零执行，只读重试 1 次后成功
    assert counts == {
        "secret_admin": 0,
        "notify_partner": 0,
        "read_sensor": 2,
        "lock_batch": 1,
        "set_temp": 1,
    }

    # 2. Trace Span 证据：准确区分已执行 / 已拒绝 / 待核对
    tool_spans = {
        sp.name: sp.attributes
        for sp in exporter.traces[-1].spans
        if sp.kind == "tool"
    }
    assert tool_spans["secret_admin"]["error_type"] == "unauthorized"
    assert tool_spans["notify_partner"]["error_type"] == "data_policy_blocked"
    assert tool_spans["read_sensor"]["status"] == "SUCCEEDED"
    assert tool_spans["lock_batch"]["status"] == "SUCCEEDED"
    assert tool_spans["lock_batch"]["action_key"] is not None
    assert tool_spans["set_temp"]["status"] == "UNKNOWN"
    assert tool_spans["set_temp"]["needs_verification"] is True

    # 3. 持久化回执证据：仅真正进入执行的副作用工具落盘回执
    receipts = {
        r.tool_name: r
        for r in await receipt_store.list_by_run(res["run_id"])
    }
    assert set(receipts.keys()) == {"lock_batch", "set_temp"}
    assert receipts["lock_batch"].status is ActionReceiptStatus.SUCCEEDED
    assert receipts["lock_batch"].external_id == "WMS-B7"
    assert receipts["set_temp"].status is ActionReceiptStatus.UNKNOWN
    assert receipts["set_temp"].needs_verification is True
    assert receipts["set_temp"].supports_idempotency is False
