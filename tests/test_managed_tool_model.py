"""OA-01～06：托管 OpenAI 参数、消息往返及分片的原子提交。"""

import json

import httpx
import pytest

from flowagent.clients.text_protocols import TextConnection
from flowagent.core.contracts import ErrorCode, FlowAgentCoreError
from tests.test_managed_text_chat import frame

pytestmark = pytest.mark.anyio
MESSAGES = [{"role": "system", "content": "系统"}, {"role": "user", "content": "看快照"}]
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]


def call(index=0, key="c1", name="lookup", arguments='{"q":1}'):
    """组装完整请求或只包含部分参数的增量。"""
    fn = {"arguments": arguments}
    obj = {"type": "function", "function": fn}
    if index is not None:
        obj["index"] = index
    if key is not None:
        obj["id"] = key
    if name is not None:
        fn["name"] = name
    return obj


def packet(calls=None, *, text=None, finish=None, field="delta"):
    """生成标准单候选响应，拒绝跨候选合并工具。"""
    message = {}
    if text is not None:
        message["content"] = text
    if calls is not None:
        message["tool_calls"] = calls
    return {"model": "actual", "choices": [{"index": 0, field: message, "finish_reason": finish}]}


def model(respond, *, stream=True):
    """配置只属于当前请求的模型端点、凭据与协议选项。"""
    from flowagent.clients.managed_tool_model import ManagedToolModel

    connection = TextConnection(
        protocol="openai_chat", endpoint="http://model.invalid/team/v1/", model="chosen",
        auth_mode="api_key", api_key="model-only", output_token_limit=800,
        protocol_options={"system_role": "developer", "output_token_field": "max_completion_tokens",
                          "reasoning_effort": "none"},
    )
    return ManagedToolModel(connection, streaming=stream, transport=httpx.MockTransport(respond))


async def test_sync_does_not_flatten_tool_messages_or_mutate_history():
    """第二个请求必须精确保留模型调用、工具回复和系统角色，摘要禁用工具。"""
    bodies = []

    def respond(request):
        """核对隔离连接和同步开关。"""
        assert request.url == "http://model.invalid/team/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer model-only"
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(200, json=packet([call(None)], field="message", finish="tool_calls"))
        return httpx.Response(200, json=packet(text="答案", field="message", finish="stop"))

    endpoint = model(respond, stream=False)
    try:
        first, = [event async for event in endpoint.stream(MESSAGES, TOOLS, {})]
        assert first.kind == "completed" and first.finish_reason == first.raw_finish_reason == "tool_calls"
        assert first.tool_calls == [{"id": "c1", "name": "lookup", "arguments": '{"q":1}'}]
        tool_round = [{"role": "assistant", "content": "", "tool_calls": [call(None)]},
                      {"role": "tool", "tool_call_id": "c1", "content": "值"}]
        result = await endpoint.complete(MESSAGES + tool_round, [], {})
        assert result.text == "答案" and result.actual_model == "actual"
        assert bodies[0]["tools"] == TOOLS and "tools" not in bodies[1]
        assert bodies[1]["messages"] == [{"role": "developer", "content": "系统"}, MESSAGES[1], *tool_round]
        assert MESSAGES[0]["role"] == "system"
        for body in bodies:
            assert body["model"] == "chosen" and not body["stream"]
            assert body["max_completion_tokens"] == 800 and "max_tokens" not in body
            assert body["reasoning_effort"] == "none"
    finally:
        await endpoint.aclose()


async def stream_packets(items):
    """走真实 SSE 解帧，不由测试替模型合并分片。"""
    def respond(request):
        """只允许一个流式网络请求。"""
        body = json.loads(request.content)
        assert body["stream"] and body["stream_options"] == {"include_usage": True}
        return httpx.Response(200, text="".join(map(frame, items)), headers={"content-type": "text/event-stream"})

    endpoint = model(respond)
    try:
        return [event async for event in endpoint.stream(MESSAGES, TOOLS, {})]
    finally:
        await endpoint.aclose()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("non_reasoning", [False, True])
async def test_citation_sampling_only_when_non_reasoning_is_explicit(streaming, non_reasoning):
    """明确关闭推理的工具连接采用低随机性，未声明的模型保留原参数。"""
    bodies = []

    def respond(request):
        """保留引用标记原文，验证同步、流式与禁用工具的最后一次总结。"""
        bodies.append(json.loads(request.content))
        reply = packet(text="值 [src_c1]", finish="stop", field="delta" if streaming else "message")
        if streaming:
            return httpx.Response(200, text=frame(reply) + frame("[DONE]"))
        return httpx.Response(200, json=reply)

    endpoint = model(respond, stream=streaming)
    if not non_reasoning:
        endpoint.connection.protocol_options.pop("reasoning_effort")
    try:
        for tools in (TOOLS, []):
            result, = [event async for event in endpoint.stream(MESSAGES, tools, {})]
            assert result.text == "值 [src_c1]"
        assert len(bodies) == 2
        for body in bodies:
            if non_reasoning:
                assert body["temperature"] == 0
            else:
                assert "temperature" not in body
    finally:
        await endpoint.aclose()


async def test_interleaved_deltas_and_usage_only_tail():
    """分片按索引还原。相同普通增量不能误当重复快照。"""
    result, = await stream_packets([
        packet([call(1, "c2", "second", '{"x":"'), call(arguments='{"q":')], text="草稿"),
        packet([call(1, None, None, "a"), call(0, None, None, "1}")]),
        packet([call(1, None, None, "a")]), packet([call(1, None, None, '"}')]),
        packet(finish="tool_calls"), {"choices": [], "usage": {"prompt_tokens": 6, "completion_tokens": 5}},
        "[DONE]",
    ])
    assert result.tool_calls == [
        {"name": "lookup", "id": "c1", "arguments": '{"q":1}'},
        {"name": "second", "id": "c2", "arguments": '{"x":"aa"}'},
    ]
    assert result.kind == "completed" and result.text == "草稿" and result.actual_model == "actual"
    assert result.usage == {"input_tokens": 6, "output_tokens": 5}


@pytest.mark.parametrize("field", ["message", "delta"])
async def test_complete_tail_snapshot_can_repeat_once_or_more(field):
    """已完成的完整调用在尾帧原样重复时只提交一个。"""
    tail = packet([call()], finish="tool_calls", field=field)
    event, = await stream_packets([packet([call()]), tail, tail, "[DONE]"])
    assert len(event.tool_calls) == 1 and event.tool_calls[0]["arguments"] == '{"q":1}'


@pytest.mark.parametrize("items", [
    [packet([call()], finish="length"), "[DONE]"], [packet([call()]), "[DONE]"],
    [packet([call()], finish="tool_calls")], [packet([call()], finish="stop"), "[DONE]"],
    [packet([call(key=None)], finish="tool_calls"), "[DONE]"],
    [packet([call(name=None)], finish="tool_calls"), "[DONE]"],
    [packet([call(), call(1, "c1")], finish="tool_calls"), "[DONE]"],
    [packet([call(2)], finish="tool_calls"), "[DONE]"],
    [packet([call()], finish="tool_calls"), packet([call(key="changed")], finish="tool_calls"), "[DONE]"],
    [packet([call()]), packet([call(name="changed")], finish="tool_calls"), "[DONE]"],
    [packet([call()]), packet([call(arguments='{"q":2}')], finish="tool_calls"), "[DONE]"],
    [packet([call()]), packet(field="message", finish="tool_calls"), "[DONE]"],
    [packet([call()]), packet([call(key=None)], field="message", finish="tool_calls"), "[DONE]"],
    [packet([call()]), packet([call(name=None)], field="message", finish="tool_calls"), "[DONE]"],
    [{"choices": [{"index": False, "delta": {"tool_calls": [call()]}, "finish_reason": "tool_calls"}]}, "[DONE]"],
    [packet([call(arguments="[1]")], finish="tool_calls"), "[DONE]"],
    [packet([call(arguments='{"q":')], finish="tool_calls"), "[DONE]"],
    [packet([call(arguments='{"q":1,"q":2}')], finish="tool_calls"), "[DONE]"],
    [packet([call(arguments='{"q":NaN}')], finish="tool_calls"), "[DONE]"],
    [packet(text="不完整", finish="length"), "[DONE]"], [packet(finish="tool_calls"), "[DONE]"],
])
async def test_invalid_stream_never_submits_a_tool(items):
    """尾帧、索引、ID、函数名或参数有歧义时拒绝整轮。"""
    with pytest.raises(FlowAgentCoreError) as raised:
        await stream_packets(items)
    assert raised.value.code is ErrorCode.MODEL_INVALID_RESPONSE


@pytest.mark.parametrize("status,code", [(401, "authentication_error"), (429, "rate_limit_error")])
async def test_http_error_is_sanitized(status, code, caplog):
    """拒绝时只暴露稳定原因，不打印模型原始报文与访问令牌。"""
    endpoint = model(lambda _: httpx.Response(status, json={"error": {"type": code, "message": "private-upstream"}}))
    try:
        with pytest.raises(FlowAgentCoreError) as caught:
            await endpoint.complete(MESSAGES, TOOLS, {})
        assert caught.value.upstream_code == code
        assert "private-upstream" not in str(caught.value) + caplog.text and "model-only" not in caplog.text
    finally:
        await endpoint.aclose()


async def test_duplicate_finish_reason_is_not_accepted():
    """上游重复 JSON 字段不能将截断覆盖为成功。"""
    endpoint = model(lambda _: httpx.Response(200, text=(
        '{"choices":[{"message":{"content":"partial"},"finish_reason":"length","finish_reason":"stop"}]}')))
    try:
        with pytest.raises(FlowAgentCoreError) as caught:
            await endpoint.complete(MESSAGES, TOOLS, {})
        assert caught.value.code is ErrorCode.MODEL_INVALID_RESPONSE
    finally:
        await endpoint.aclose()


async def test_error_event_with_terminal_marker_is_not_success():
    """显式错误事件优先于帧内容中的结束标记。"""
    data = frame(packet([call()], finish="tool_calls")) + "event: error\ndata: [DONE]\n\n"
    endpoint = model(lambda _: httpx.Response(200, text=data))
    try:
        with pytest.raises(FlowAgentCoreError):
            _ = [event async for event in endpoint.stream(MESSAGES, TOOLS, {})]
    finally:
        await endpoint.aclose()


@pytest.mark.parametrize("streaming", [True, False])
async def test_unusable_answer_still_accounts_for_consumed_tokens(streaming):
    """拒绝截断内容仍须累计上游用量，下一次调用不覆盖。"""
    from flowagent.core.context import RunContext, default_budget

    def respond(request):
        """为两种协议模式各生成明确记录过 token 的无效输出。"""
        data = packet(text="不完整", finish="length", field="delta" if streaming else "message")
        data["usage"] = {"prompt_tokens": 12, "completion_tokens": 3}
        return (httpx.Response(200, text=frame(data) + frame("[DONE]")) if streaming
                else httpx.Response(200, json=data))

    endpoint = model(respond, stream=streaming)
    ctx = RunContext(model=endpoint, budget=default_budget())
    try:
        for _ in range(2):
            with pytest.raises(FlowAgentCoreError):
                if streaming:
                    _ = [event async for event in ctx.stream_model(MESSAGES, TOOLS, {})]
                else:
                    await ctx.complete_model(MESSAGES, TOOLS, {})
        assert (ctx.usage.model_requests, ctx.usage.tokens_in, ctx.usage.tokens_out) == (2, 24, 6)
    finally:
        await endpoint.aclose()


async def test_usage_tail_is_kept_after_length():
    """截断后仍要计入单独发送的用量帧。"""
    with pytest.raises(FlowAgentCoreError) as raised:
        await stream_packets([packet(text="截断", finish="length"),
                              {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 3}}, "[DONE]"])
    assert raised.value.model_event.usage == {"input_tokens": 12, "output_tokens": 3}


@pytest.mark.parametrize("field", ["model", "text", "finish"])
async def test_response_cannot_echo_request_secrets(field, caplog):
    """上游响应复述访问凭据时不允许进入完成事件和异常元数据。"""
    message = packet(text="model-only" if field == "text" else "内容",
                     finish="model-only" if field == "finish" else "stop", field="message")
    if field == "model":
        message["model"] = "model-only"
    endpoint = model(lambda _: httpx.Response(200, json=message))
    try:
        with pytest.raises(FlowAgentCoreError) as raised:
            await endpoint.complete(MESSAGES, TOOLS, {})
        assert "model-only" not in str(raised.value.model_event) + str(raised.value) + caplog.text
    finally:
        await endpoint.aclose()
