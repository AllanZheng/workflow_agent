"""共享 Agent 循环：模型—工具迭代、批次校验、重复调用守卫与单轮恢复。

规则落点（技术方案 §3.2/§3.4）：
- 每轮先校验整个批次再执行；非法批次（未知工具/混合终端/参数非法）零部分执行，
  以工具错误消息反馈模型修正（普通工具参数错误受总额度约束）。
- 终端业务工具独占一轮：返回已校验 RunResult 后直接结束，不追加模型改写。
- 允许工具的轮次正文一律缓冲，仅在无待执行工具、完整结束、正文有效时发布。
- 单轮恢复：可恢复通信错误或无效/空响应（该响应未执行任何工具）最多重发一次；
  重发计入模型额度；身份拒绝不重试。
- 自主路径重复守卫：同一工具+相同有效参数第二次调用前终止（DUPLICATE_TOOL_CALL）；
  load_skill 缓存命中与安全读重试不算重复。
"""
from __future__ import annotations

from contextlib import aclosing
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from flowagent.core.context import BudgetExceeded, await_capability
from flowagent.core.contracts import (
    ErrorCode,
    EventKind,
    FlowAgentCoreError,
    RunResult,
    Skills,
    Status,
    ToolCallSpec,
    ToolResultData,
    Tools,
    TracedTools,
)
from flowagent.core.tool_executor import ToolExecutor

logger = logging.getLogger("flowagent.agent")

_RECOVERABLE_CODES = {
    ErrorCode.MODEL_TIMEOUT,
    ErrorCode.MODEL_UPSTREAM_ERROR,
    ErrorCode.MODEL_INVALID_RESPONSE,
}
_LOAD_SKILL = "load_skill"


@dataclass
class LocalTool:
    """本地工具：进程内处理器；terminal=True 时其 RunResult 直接成为终态。"""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    handler: Callable[[dict[str, Any], Any], Awaitable[ToolResultData]] | None = None
    terminal: bool = False


class ToolRegistry:
    """本轮执行的合并工具目录：本地工具（含终端）+ 远程 MCP + load_skill。"""

    def __init__(
        self, *, remote: Tools | TracedTools | None = None, local: list[LocalTool] | None = None,
        skills: Skills | None = None,
    ) -> None:
        self.remote = remote
        self.traced = remote if isinstance(remote, TracedTools) else None
        self.local = {tool.name: tool for tool in (local or [])}
        if len(self.local) != len(local or []):
            raise FlowAgentCoreError(ErrorCode.CAPABILITY_UNAVAILABLE, "ambiguous local tool name")
        self.skills = skills
        self._remote_specs: list[ToolCallSpec] = []
        self._skill_bodies: dict[str, str] = {}

    async def list(self) -> list[ToolCallSpec]:
        specs: list[ToolCallSpec] = []
        if self.remote is not None:
            self._remote_specs = await self.remote.list()
            specs.extend(self._remote_specs)
        if self.local:
            specs.extend(
                ToolCallSpec(name=t.name, description=t.description, input_schema=t.input_schema)
                for t in self.local.values())
        if self.skills is not None and self.skills.catalog():
            catalog = self.skills.catalog()
            enum_ids = sorted(str(item["skill_id"]) for item in catalog)
            specs.append(ToolCallSpec(
                name=_LOAD_SKILL,
                description="加载指定 Skill 的正文（目录不算使用；正文中的工具引用已解析）",
                input_schema={
                    "type": "object",
                    "properties": {"skill_id": {"type": "string", "enum": enum_ids}},
                    "required": ["skill_id"],
                },
            ))
        return specs

    async def call_local(self, name: str, arguments: dict[str, Any], ctx: Any = None) -> ToolResultData:
        if name == _LOAD_SKILL and self.skills is not None:
            skill_id = str(arguments.get("skill_id") or "")
            try:
                if skill_id not in self._skill_bodies:
                    # 只统计实际开始的正文加载，缓存命中不重复计数。
                    if ctx is not None:
                        ctx.usage.skill_loads += 1
                    self._skill_bodies[skill_id] = await self.skills.load(skill_id)
                return ToolResultData.success(self._skill_bodies[skill_id])
            except FlowAgentCoreError as exc:
                if exc.code in (ErrorCode.AUTHORIZATION_DENIED, ErrorCode.CANCELLED_BY_USER,
                                ErrorCode.DEADLINE_EXCEEDED, ErrorCode.MAIN_DEADLINE_EXCEEDED):
                    raise
                return ToolResultData.error(str(exc), ErrorCode.SKILL_LOAD_FAILED.value)
            except Exception as exc:  # noqa: BLE001 - Skill 失败不终止循环
                return ToolResultData.error(f"skill load failed: {exc}", ErrorCode.SKILL_LOAD_FAILED.value)
        tool = self.local.get(name)
        if tool is None or tool.handler is None:
            return ToolResultData.error(f"unknown local tool: {name}", ErrorCode.TOOL_ARGUMENT_INVALID.value)
        return await tool.handler(arguments, ctx)

    @property
    def loaded_skills(self) -> list[str]:
        return sorted(self._skill_bodies)


@dataclass
class AgentOutcome:
    """循环出口：发布正文，或终端工具的已校验 RunResult。"""

    text: str | None = None
    terminal: RunResult | None = None
    rounds: int = 0

    @property
    def is_terminal(self) -> bool:
        return self.terminal is not None


async def run_agent(
    ctx: Any,  # RunContext（避免循环导入用 Any；结构由 core.context 定义）
    *,
    system_prompt: str,
    user_message: str,
    history: list[dict[str, Any]],
    registry: ToolRegistry,
    duplicate_guard: bool = True,
    limits: dict[str, Any] | None = None,
) -> AgentOutcome:
    """执行模型—工具循环至发布正文或终端工具结果。

    错误经 FlowAgentCoreError 抛出（含 MODEL_BUDGET_EXCEEDED / DUPLICATE_TOOL_CALL /
    CONTEXT_LIMIT_EXCEEDED / MODEL_INVALID_RESPONSE 等），由 Runner 统一进入兜底。
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    messages.extend(dict(item) for item in history)
    messages.append({"role": "user", "content": user_message})

    policy = ctx.managed_chat.tool_chat if ctx.managed_chat is not None else None
    if policy and not ctx.budget.model_available():
        raise FlowAgentCoreError(ErrorCode.MODEL_BUDGET_EXCEEDED, "model budget exhausted")
    schemas = _tool_schemas(await await_capability(ctx, registry.list()))
    if policy:
        ctx.diagnostics["tool_aliases"] = [schema["function"]["name"] for schema in schemas]
        if policy["policy"] == "required" and not schemas:
            raise FlowAgentCoreError(ErrorCode.AUTHORIZATION_DENIED, "tool_not_allowed",
                                     upstream_code="tool_not_allowed")
    executor = ToolExecutor(registry, schemas, duplicate_guard=duplicate_guard)
    traced_ids: set[str] = set()
    rounds = 0

    while True:
        ctx.check_cancel()
        ctx.step = f"agent-round-{rounds}"
        ctx.emit(EventKind.STEP_STARTED, {"round": rounds})
        summary = bool(policy and rounds >= policy["max_rounds"])
        active_schemas = [] if summary else schemas

        # ---- 一次模型请求（含单轮恢复）----
        try:
            await ctx.budget.reserve_model()
        except BudgetExceeded as exc:
            raise FlowAgentCoreError(
                ErrorCode.MODEL_BUDGET_EXCEEDED, str(exc)) from exc
        _ensure_context_budget(ctx, messages, active_schemas)
        completed = None
        retried = False
        while True:
            try:
                call_limits = {"timeout_ms": ctx.budget.remaining_main_ms()} if policy else limits
                completed = await _consume_stream(ctx, messages, active_schemas, call_limits)
                if _invalid_response(completed):
                    # 无效/空响应在未执行任何工具时同样享有一次重发（§3.3）。
                    raise FlowAgentCoreError(
                        ErrorCode.MODEL_INVALID_RESPONSE,
                        f"empty or truncated response: finish={completed.finish_reason}",
                    )
            except FlowAgentCoreError as exc:
                if exc.code is ErrorCode.AUTHORIZATION_DENIED or retried:
                    raise
                if exc.code not in _RECOVERABLE_CODES:
                    raise
                # 托管工具响应损坏、没有重试余额或上游明确拒绝时不重放决策。
                if policy and (exc.code == ErrorCode.MODEL_INVALID_RESPONSE or not ctx.budget.model_available()
                               or exc.upstream_code in ("invalid_request_error", "upstream_http_400",
                                                        "upstream_http_404", "upstream_http_422")):
                    raise
                # 单轮恢复：未发布正文且该响应未执行任何工具，重发一次。
                retried = True
                ctx.usage.model_retries += 1
                logger.warning(
                    "model_round_retry run_id=%s round=%s code=%s",
                    ctx.run_id, rounds, exc.code.value,
                )
                try:
                    await ctx.budget.reserve_model()
                except BudgetExceeded as exc2:
                    raise FlowAgentCoreError(
                        ErrorCode.MODEL_BUDGET_EXCEEDED, str(exc2)) from exc2
                continue
            break

        if not summary:
            rounds += 1
        if policy:
            ctx.diagnostics["tool_rounds"] = rounds
            ctx.diagnostics["managed_model"] = {
                "actual_model": completed.actual_model, "finish_reason": completed.finish_reason,
                "raw_finish_reason": completed.raw_finish_reason, "truncated": False,
            }
        tool_calls = completed.tool_calls or []
        if not tool_calls:
            text = (completed.text or "").strip()
            ctx.emit(EventKind.STEP_FINISHED, {"round": rounds if summary else rounds - 1, "published": not policy})
            return AgentOutcome(text=text, rounds=rounds)
        if policy:
            if summary or not active_schemas:
                raise FlowAgentCoreError(ErrorCode.AUTHORIZATION_DENIED, "tool_not_allowed",
                                         upstream_code="tool_not_allowed")
            if not ctx.budget.model_available():
                raise FlowAgentCoreError(ErrorCode.MODEL_BUDGET_EXCEEDED, "no model request left for summary")

        # 不能关联工具响应的 ID 属于协议损坏，不发送孤立 tool 消息。
        ids = [call.get("id") for call in tool_calls if isinstance(call, dict)]
        if (len(ids) != len(tool_calls) or any(not isinstance(item, str) or not item.strip() for item in ids)
                or len(set(ids)) != len(ids) or traced_ids.intersection(ids)):
            raise FlowAgentCoreError(ErrorCode.MODEL_INVALID_RESPONSE, "tool call ids are missing or duplicated")
        if registry.traced is not None:
            traced_ids.update(ids)
        assistant_message = {
            "role": "assistant", "content": completed.text or "",
            "tool_calls": [
                {"id": call["id"], "type": "function", "function": {
                    "name": call.get("name"),
                    "arguments": json.dumps(call["arguments"], ensure_ascii=False)
                    if isinstance(call.get("arguments"), dict) else call.get("arguments") or ""}}
                for call in tool_calls
            ],
        }
        messages.append(assistant_message)
        terminal = await executor.execute(ctx, tool_calls, messages)
        if terminal is not None:
            return AgentOutcome(terminal=terminal, rounds=rounds)
        if policy:
            ctx.emit(EventKind.STEP_FINISHED, {"round": rounds - 1, "published": False})


def _invalid_response(completed: Any) -> bool:
    """无效响应判定：截断（finish=length）、空文本且无工具调用。"""
    if (completed.finish_reason or "stop") == "length":
        return True
    if not (completed.tool_calls or []) and not (completed.text or "").strip():
        return True
    return False


def _tool_schemas(specs: list[ToolCallSpec]) -> list[dict[str, Any]]:
    """ToolCallSpec → OpenAI functions schema。"""
    return [
        {"type": "function", "function": {
            "name": spec.name, "description": spec.description,
            "parameters": {"type": "object"} if spec.input_schema == {} else spec.input_schema,
        }}
        for spec in specs
    ]


async def _execute_remote(ctx: Any, registry: ToolRegistry, name: str, arguments: dict) -> ToolResultData:
    """保留固定任务的单工具接口，单项也走共享预检和额度管理。"""
    schemas = _tool_schemas(await await_capability(ctx, registry.list()))
    executor = ToolExecutor(registry, schemas, duplicate_guard=False)
    return await executor.execute_one(ctx, name, arguments)


async def _consume_stream(
    ctx: Any, messages: list[dict[str, Any]], schemas: list[dict[str, Any]],
    limits: dict[str, Any] | None,
) -> Any:
    """消费一次模型流：主阶段墙钟硬截止 + 缓冲正文增量，返回 completed。"""
    from flowagent.core.context import aiter_with_deadline

    completed = None
    managed = ctx.managed_chat if hasattr(ctx, "managed_chat") else None
    remaining = ctx.budget.remaining_main_ms()
    stream = aiter_with_deadline(
        ctx.stream_model(messages, schemas, limits or {}),
        remaining if managed else max(1_000.0, remaining),
    )
    async with aclosing(stream):
        async for event in stream:
            if event.kind == "completed":
                completed = event
            elif managed and managed.live_text and event.kind == "text_delta" and event.text:
                # 实时正文沿用 Runner 的有界队列与取消检查。
                await await_capability(ctx, ctx.emit_async(EventKind.TEXT_DELTA, {"text": event.text}))
    if completed is None:
        raise FlowAgentCoreError(ErrorCode.MODEL_INVALID_RESPONSE, "stream ended without completed")
    return completed


def _ensure_context_budget(ctx: Any, messages: list[dict[str, Any]], schemas: list[dict[str, Any]]) -> None:
    """每次请求的 UTF-8 字节预算（提示/历史/schema/工具结果）。"""
    payload = json.dumps({"messages": messages, "tools": schemas}, ensure_ascii=False)
    if not ctx.budget.fits_context(payload):
        raise FlowAgentCoreError(
            ErrorCode.CONTEXT_LIMIT_EXCEEDED,
            f"context bytes exceeded: {len(payload.encode('utf-8'))} > {ctx.budget.context_bytes}",
        )


def make_terminal_tool_result(
    *, run_id: str, status: Status, reply: str, output: dict[str, Any] | None,
) -> ToolResultData:
    """终端业务包装器产出已校验 RunResult 的便捷构造（业务侧使用）。"""
    return ToolResultData.terminal_result(RunResult(
        run_id=run_id, status=status, reply=reply, output=output,
    ))
