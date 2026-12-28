"""chat 问答工作流：共享 Agent 循环，可自动加载 Skill、调用 MCP、选择终端业务工具。

M1 形态：普通问答 + Skill/MCP；终端业务工具（群分析等）由装配层注入 local_tools，
其 RunResult 已校验，直接成为执行终态（不追加模型改写）。
"""
from __future__ import annotations

import re
from typing import Any

from flowagent.core.agent import AgentOutcome, LocalTool, ToolRegistry, _consume_stream, run_agent
from flowagent.core.contracts import ErrorCode, FlowAgentCoreError, RunResult, Status, WorkflowSpec

DEFAULT_CHAT_SYSTEM_PROMPT = (
    "你是业务助手。回答用户问题；需要外部信息时使用提供的工具或加载 Skill；"
    "缺少必要条件时明确说明需要补充什么；不得虚构工具结果、数据或引用。"
)


def build_chat_workflow(
    *,
    system_prompt: str | None = None,
    terminal_tools: list[LocalTool] | None = None,
) -> WorkflowSpec:
    """构造 chat 工作流；terminal_tools 由装配层按可用性注入（不可用流程不暴露）。"""
    prompt = system_prompt or DEFAULT_CHAT_SYSTEM_PROMPT
    tools = list(terminal_tools or [])

    async def preflight(inputs: dict[str, Any], ctx: Any) -> str | None:
        # chat 无绑定依赖；平台模式下能力可用性由请求级组装决定。
        return None

    async def run(inputs: dict[str, Any], ctx: Any) -> RunResult:
        message = str(inputs.get("message") or inputs.get("question") or "")
        if not message.strip():
            raise FlowAgentCoreError(ErrorCode.INVALID_INPUT, "chat requires message")
        history = [dict(item) for item in inputs.get("history") or []]
        if ctx.managed_chat is not None:
            if ctx.managed_chat.tool_chat is not None:
                return await _managed_tools(ctx, message, history)
            return await _managed_text(ctx, message, history)
        # 请求级事实（analysis_target/continuation 等）供终端业务工具读取；
        # 不含凭据；模型参数不决定控制值。
        ctx.diagnostics["_inputs"] = {
            "analysis_target": inputs.get("analysis_target"),
            "request_metadata": inputs.get("request_metadata"),
            "continuation": inputs.get("continuation"),
        }
        registry = ToolRegistry(remote=ctx.tools, skills=ctx.skills, local=tools)
        outcome: AgentOutcome = await run_agent(
            ctx, system_prompt=prompt, user_message=message, history=history,
            registry=registry, duplicate_guard=False,
        )
        return _outcome_result(outcome)

    return WorkflowSpec(name="chat", run=run, preflight=preflight)


async def _managed_tools(ctx, message, history):
    """托管工具聊天只访问 GAP 交付的只读网关，不加载本机或平台 V3 技能。"""
    options = ctx.managed_chat
    required = options.tool_chat["policy"] == "required"
    rule = "回答前必须调用获准的工具取得有效资料。" if required else "普通问题直接回答，涉及外部数据时先使用工具查询。"
    system = "\n\n".join(filter(None, [options.system, (
        rule + "请使用原生工具调用，不能用文字模拟调用。只依据本轮工具结果回答数据问题。"
        "收到结果后给出简明答案，保留数值和单位，并原样附上结果中的 [src_...] 来源标记。"
        "不要编造标记，不引用历史来源。无结果时如实说明。"
    )]))
    outcome = await run_agent(ctx, system_prompt=system, user_message=message, history=history,
                              registry=ToolRegistry(remote=ctx.tools), duplicate_guard=False)
    sources = {row["source_ref"] for row in ctx.evidence.get("tool_calls", [])
               if row["dispatched"] and row["status"] == "success" and row["source_ref"]}
    text = outcome.text or ""
    references = set(re.findall(r"\[(src_[^\]\r\n]*)\]", text))
    if references - sources:
        raise FlowAgentCoreError(ErrorCode.OUTPUT_INVALID, "tool_evidence_mismatch",
                                 upstream_code="tool_evidence_mismatch")
    if (required or sources) and not references:
        raise FlowAgentCoreError(ErrorCode.OUTPUT_INVALID, "tool_evidence_missing",
                                 upstream_code="tool_evidence_missing")
    if len(text.encode("utf-8")) > 65536:
        raise FlowAgentCoreError(ErrorCode.OUTPUT_INVALID, "chat_response_too_large",
                                 upstream_code="chat_response_too_large")
    return _outcome_result(outcome)


async def _managed_text(ctx, message, history):
    options = ctx.managed_chat
    messages = [{"role": "system", "content": options.system or DEFAULT_CHAT_SYSTEM_PROMPT},
                *history, {"role": "user", "content": message}]
    # 由上游判定输入超限；本地不以旧字节预算触发压缩。
    await ctx.budget.reserve_model()
    limits = {"timeout_ms": ctx.budget.remaining_main_ms()}
    result = (await _consume_stream(ctx, messages, [], limits) if options.streaming
              else await ctx.complete_model(messages, [], limits))
    return RunResult(
        run_id="", status=Status.COMPLETED, reply=result.text,
        managed_text={
            "finish_reason": result.finish_reason, "raw_finish_reason": result.raw_finish_reason,
            "actual_model": result.actual_model, "truncated": result.finish_reason == "output_limit",
        },
    )


def _outcome_result(outcome: AgentOutcome) -> RunResult:
    if outcome.is_terminal:
        return outcome.terminal  # type: ignore[return-value]
    return RunResult(
        run_id="", status=Status.COMPLETED, reply=outcome.text or "",
        execution_path="workflow",
    )
