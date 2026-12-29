"""BT-01～08：共享工具批次预检、并发预占与派发证据。"""

import asyncio

import pytest

from flowagent.core.agent import LocalTool, ToolRegistry, run_agent
from flowagent.core.contracts import ErrorCode, FlowAgentCoreError, RunResult, Status, ToolResultData
from tests.native_helpers import FakeModel, FakeSkills, FakeTools, make_context

pytestmark = pytest.mark.anyio
SCHEMA = {"type": "object", "properties": {"key": {"type": "integer"}},
          "required": ["key"], "additionalProperties": False}
CATALOG = [{"name": "read", "input_schema": SCHEMA}]


@pytest.fixture
def anyio_backend():
    """执行上下文使用 asyncio 的预算锁和取消信号。"""
    return "asyncio"


def read(number, name="read"):
    """构造可按 ID 追踪的一次模型请求。"""
    return {"id": f"model-{number}", "name": name, "arguments": {"key": number}}


def context(*calls, tools=None, remaining=2, skills=None):
    """设置两轮脚本，最后一轮记录工具回填。"""
    model = FakeModel([FakeModel.tool_turn(*calls), FakeModel.text_turn("已结束")])
    ctx = make_context(model=model, tools=tools or FakeTools(CATALOG), skills=skills)
    ctx.budget.mcp_total = remaining
    return ctx


async def drive(ctx, local=None):
    """从实际 Agent 入口进入新执行器。"""
    registry = ToolRegistry(remote=ctx.tools, local=local, skills=ctx.skills)
    return await run_agent(ctx, system_prompt="", user_message="查资料", history=[], registry=registry)


@pytest.mark.parametrize("bad", ["{", "[]", "{}", '{"key":true}', '{"key":1,"other":2}', '{"key":"1"}',
                                 '{"key":1,"key":2}', '{"key":NaN}', None])
async def test_invalid_second_call_rejects_entire_batch_and_pairs_errors(bad):
    """原始对象逐个验 Schema，工具参数不能由校验器转换。"""
    ctx = context(read(1), {**read(2), "arguments": bad})
    await drive(ctx)
    assert not ctx.tools.calls and ctx.budget.mcp_spent == ctx.usage.mcp_attempts == 0
    replies = [msg for msg in ctx.model.requests[-1]["messages"] if msg["role"] == "tool"]
    assert [msg["tool_call_id"] for msg in replies] == ["model-1", "model-2"]
    assert all(msg["content"].startswith("[TOOL ERROR]") for msg in replies)


@pytest.mark.parametrize("limit", [0, 1])
async def test_insufficient_budget_dispatches_nothing(limit):
    """余额不足时不能执行第一项。"""
    ctx = context(read(1), read(2), remaining=limit)
    with pytest.raises(FlowAgentCoreError) as failure:
        await drive(ctx)
    assert failure.value.code == ErrorCode.TOOL_BUDGET_EXCEEDED
    assert ctx.tools.calls == [] and ctx.budget.mcp_spent == ctx.usage.mcp_attempts == 0


class GuardedTools(FakeTools):
    """可控授权和等待窗口，确保仅通过带独立调用号的接口派发。"""

    def __init__(self):
        """默认首项开始后等待外部许可。"""
        super().__init__(CATALOG)
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.allowed = True
        self.refs = []

    def allows(self, name):
        """模拟授权生效和撤销。"""
        return name == "read" and self.allowed

    async def call_traced(self, name, arguments, call_ref):
        """在派发后暂停，方便观测锁和余额。"""
        self.refs.append(call_ref)
        self.started.set()
        await self.release.wait()
        return await super().call(name, arguments)

    async def call(self, name, arguments):
        """实现带关联号的适配器后不可降级为无关联号的旧调用。"""
        raise AssertionError("wrong dispatch method")


@pytest.mark.parametrize("stop", ["cancel", "revoke", "deadline", None])
async def test_budget_spent_only_for_dispatched_items(stop):
    """按序执行，第一项结束前已预占全部额度，但不会持锁等待网络。"""
    tools = GuardedTools()
    ctx = context(read(1), read(2), tools=tools)
    task = asyncio.create_task(drive(ctx))
    try:
        await asyncio.wait_for(tools.started.wait(), 1)
        assert ctx.budget.mcp_spent == 2 and ctx.usage.mcp_attempts == len(tools.refs) == 1
        assert not ctx.budget._lock.locked()
        if stop == "cancel":
            ctx.cancel()
        elif stop == "revoke":
            tools.allowed = False
        elif stop == "deadline":
            ctx.budget.main_deadline_ms = 0
    finally:
        tools.release.set()
        result, = await asyncio.gather(task, return_exceptions=True)
    if stop:
        assert isinstance(result, FlowAgentCoreError)
        assert result.code == {"cancel": ErrorCode.CANCELLED_BY_USER, "revoke": ErrorCode.AUTHORIZATION_DENIED,
                               "deadline": ErrorCode.MAIN_DEADLINE_EXCEEDED}[stop]
    else:
        assert result.text == "已结束" and [args["key"] for _, args in tools.calls] == [1, 2]
    count = 1 if stop else 2
    assert len(set(tools.refs)) == ctx.budget.mcp_spent == ctx.usage.mcp_attempts == count
    rows = [row for row in ctx.evidence["tool_calls"] if row["dispatched"]]
    assert [row["model_call_id"] for row in rows] == ["model-1", "model-2"][:count]
    assert [row["call_ref"] for row in rows] == tools.refs
    assert not set(tools.refs).intersection({"model-1", "model-2"})
    if stop in ("cancel", "deadline"):
        assert rows[0]["status"] == "unknown"
    else:
        assert rows[0]["status"] == "success"


async def test_two_batches_compete_for_last_two_slots():
    """两个执行上下文竞争同一账本，只允许一个完整批次进入。"""
    contexts = [context(read(1), read(2)) for _ in range(2)]
    contexts[1].budget = contexts[0].budget
    results = await asyncio.gather(*(drive(ctx) for ctx in contexts), return_exceptions=True)
    assert sorted(len(ctx.tools.calls) for ctx in contexts) == [0, 2]
    assert [exc.code for exc in results if isinstance(exc, FlowAgentCoreError)] == [ErrorCode.TOOL_BUDGET_EXCEEDED]


@pytest.mark.parametrize("limit", [1, 2])
async def test_same_skill_twice_costs_one_slot_and_no_mcp_attempt(limit):
    """同批两项同名 Skill 和远程查询仅需两个工具名额。"""
    load = {"name": "load_skill", "arguments": {"skill_id": "s1"}}
    ctx = context({**load, "id": "a"}, {**load, "id": "b"}, read(3), skills=FakeSkills(), remaining=limit)
    if limit == 1:
        with pytest.raises(FlowAgentCoreError) as caught:
            await drive(ctx)
        assert caught.value.code == ErrorCode.TOOL_BUDGET_EXCEEDED
        assert ctx.skills.load_calls == [] and not ctx.tools.calls and ctx.budget.mcp_spent == 0
    else:
        await drive(ctx)
        assert ctx.skills.load_calls == ["s1"] and ctx.budget.mcp_spent == 2
        assert ctx.usage.skill_loads == ctx.usage.mcp_attempts == 1


async def test_unavailable_name_and_terminal_constraints():
    """未知工具、混合终端零执行，合法终端独占一次。"""
    calls = []

    async def terminal(args, ctx):
        """直接交付业务结果，不追加模型。"""
        calls.append(args)
        return ToolResultData.terminal_result(RunResult(ctx.run_id, Status.COMPLETED, "terminal"))

    local = [LocalTool(name="finish", handler=terminal, terminal=True)]
    for name in ("unknown", "finish"):
        ctx = context(read(1), read(2, name))
        await drive(ctx, local)
        assert not ctx.tools.calls and not calls and not ctx.budget.mcp_spent
    ctx = context(read(1, "finish"))
    result = await drive(ctx, local)
    assert result.terminal.reply == "terminal" and calls == [{"key": 1}] and ctx.model.call_count == 1


async def test_unauthorized_call_is_checked_before_batch():
    """目录内的后项也可能在模型等待期间失效。"""
    tools = GuardedTools()
    tools.catalog_entries = [*CATALOG, {"name": "revoked", "input_schema": SCHEMA}]
    tools.release.set()
    ctx = context(read(1), read(2, "revoked"), tools=tools)
    with pytest.raises(FlowAgentCoreError) as rejected:
        await drive(ctx)
    assert rejected.value.code is ErrorCode.AUTHORIZATION_DENIED
    assert not tools.refs and ctx.usage.mcp_attempts == ctx.budget.mcp_spent == 0


async def test_recursive_schema_cannot_dispatch():
    """无法得到有效约束的循环引用不能让前面的合法调用先执行。"""
    tools = FakeTools([*CATALOG, {"name": "loop", "input_schema": {"$ref": "#"}}])
    ctx = context(read(1), read(2, "loop"), tools=tools)
    await drive(ctx)
    assert not tools.calls and not ctx.usage.mcp_attempts


@pytest.mark.parametrize("fault", [ToolResultData.unknown("unknown"),
                                    ToolResultData.error("denied", "tool_not_allowed")])
async def test_gateway_rejection_is_terminal_even_as_a_return_value(fault):
    """网关明确撤权或派发结果不明，禁止第二次查询与模型兜底。"""
    tools = GuardedTools()
    tools.results["read"] = fault
    tools.release.set()
    ctx = context(read(1), read(2), tools=tools)
    with pytest.raises(FlowAgentCoreError) as failure:
        await drive(ctx)
    assert failure.value.upstream_code == ("unknown" if fault.status == "unknown" else "tool_not_allowed")
    assert len(tools.calls) == ctx.budget.mcp_spent == ctx.usage.mcp_attempts == ctx.usage.model_requests == 1
    assert ctx.evidence["tool_calls"][0]["status"] == fault.status


@pytest.mark.parametrize("schema", [False, None, []])
async def test_invalid_schema_is_never_replaced_with_a_permissive_default(schema):
    """只有缺省空字典可使用默认的对象约束。"""
    tools = FakeTools([*CATALOG, {"name": "bad", "input_schema": schema}])
    ctx = context(read(1), read(2, "bad"), tools=tools)
    with pytest.raises(FlowAgentCoreError):
        await drive(ctx)
    assert ctx.usage.mcp_attempts == ctx.usage.model_requests == 0


async def test_traced_ids_are_unique_across_turns():
    """同一个 Run 内复用模型调用号会让跨轮回填歧义。"""
    tools = GuardedTools()
    tools.release.set()
    ctx = context(read(1), tools=tools)
    ctx.model.turns.insert(1, FakeModel.tool_turn({**read(2), "id": "model-1"}))
    with pytest.raises(FlowAgentCoreError) as rejected:
        await drive(ctx)
    assert rejected.value.code is ErrorCode.MODEL_INVALID_RESPONSE
    assert len(tools.calls) == ctx.usage.mcp_attempts == 1


async def test_local_names_are_unambiguous():
    """同名普通工具不得覆盖终端工具。"""
    with pytest.raises(FlowAgentCoreError):
        ToolRegistry(local=[LocalTool("finish", terminal=True), LocalTool("finish")])


async def test_rejected_authorization_pairs_all_ids():
    """越权时本批有配对的诊断，仍拒绝继续推理。"""
    from flowagent.core.tool_executor import ToolExecutor

    tools = GuardedTools()
    tools.allowed = False
    executor = ToolExecutor(ToolRegistry(remote=tools), [{"function": {"name": "read", "parameters": SCHEMA}}],
                            duplicate_guard=True)
    messages = []
    with pytest.raises(FlowAgentCoreError):
        await executor.execute(context(tools=tools), [read(1), read(2)], messages)
    assert [m["tool_call_id"] for m in messages] == ["model-1", "model-2"]


async def test_main_deadline_is_checked_in_actual_skill_dispatch():
    """额度已预占但调度前主阶段到期，未派发的加载不计费。"""
    from flowagent.core.tool_executor import ToolExecutor

    skills = FakeSkills()
    ctx = context(skills=skills)
    tool = {"function": {"name": "load_skill", "parameters": {"type": "object"}}}
    executor = ToolExecutor(ToolRegistry(skills=skills), [tool], duplicate_guard=True)
    asyncio.get_running_loop().call_soon(setattr, ctx.budget, "main_deadline_ms", 0)
    with pytest.raises(FlowAgentCoreError) as caught:
        await executor.execute_one(ctx, "load_skill", {"skill_id": "s1"})
    assert caught.value.code is ErrorCode.MAIN_DEADLINE_EXCEEDED
    assert not skills.load_calls and not ctx.budget.mcp_spent


@pytest.mark.parametrize(("value", "valid"), [
    ({"found": False}, False), ({"success": False, "message": "empty"}, False),
    ({"data": {"rows": []}}, False), ({"ok": True}, False), ({"status": "failed"}, False),
    ({"data": []}, False), ({"ok": True, "value": 0}, True),
    ({"data": {"rows": [{"item": 0}]}}, True), ({"answer": False}, True),
    ({"rows": [None]}, False), ({"items": [{}]}, False),
    ({"results": [{"success": False, "value": 2}]}, False),
    ({"data": {"records": [{"field": "   "}, {"sub": [[], {}]}]}}, False),
    ({"items": [None, {"answer": False}]}, True), ({"rows": [{"value": 0}]}, True),
])
async def test_usable_data_is_required_for_a_source(value, valid):
    """空集合、失败封装和单纯确认不签发来源，真实的零值保留。"""
    from flowagent.core.tool_executor import has_evidence

    assert has_evidence(value) is valid
