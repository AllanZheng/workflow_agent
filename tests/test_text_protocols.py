"""用与平台相同的协议样例验证 FlowAgent 请求级模型。"""

import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

CONTRACT = json.loads((Path(__file__).parent / "fixtures/text_chat_contracts.json").read_text("utf-8"))
CASES = CONTRACT["cases"]
MESSAGES = [
    {"role": "system", "content": CONTRACT["system"]},
    *CONTRACT["history"], {"role": "user", "content": CONTRACT["message"]},
]


class Chunks(httpx.AsyncByteStream):
    def __init__(self, frames):
        lines = []
        for frame in frames:
            event = f"event: {frame['type']}\r\n" if isinstance(frame, dict) and "type" in frame else ""
            payload = frame if isinstance(frame, str) else json.dumps(frame, ensure_ascii=False)
            lines.append(f"{event}data: {payload}\r\n\r\n")
        self.body = "".join(lines).encode()

    async def __aiter__(self):
        # 上游字节切分不得影响正文边界。
        for byte in self.body:
            yield bytes([byte])


def make_model(case, client, *, key=None, name=None):
    assert importlib.util.find_spec("flowagent.clients.text_protocols") is not None, "缺少托管文本协议"
    from flowagent.clients.model import ManagedTextModel
    from flowagent.clients.text_protocols import TextConnection

    return ManagedTextModel(
        TextConnection(
            protocol=case["protocol"], auth_mode=case["auth_mode"], endpoint=CONTRACT["endpoint"],
            model=name or case["model"], api_key=key or (CONTRACT["api_key"] if case["auth_mode"] == "api_key" else None),
            output_token_limit=CONTRACT["output_token_limit"], protocol_options=case["protocol_options"],
        ),
        client=client,
    )


def test_concurrent_connections_use_their_own_keys():
    async def scenario():
        seen = set()
        both = asyncio.Event()

        async def respond(request):
            seen.add((request.url.path, request.headers.get("x-api-key") or request.headers.get("x-goog-api-key")))
            if len(seen) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 2)
            case = CASES[1] if request.url.path.endswith("/messages") else CASES[2]
            return httpx.Response(200, json=case["response"])

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            results = await asyncio.gather(
                make_model(CASES[1], client, key="claude-only").complete(MESSAGES, [], {}),
                make_model(CASES[2], client, key="gemini-only").complete(MESSAGES, [], {}),
            )
        assert seen == {("/team/v1/messages", "claude-only"), ("/team/v1/models/gemini-test:generateContent", "gemini-only")}
        assert [result.actual_model for result in results] == ["claude-reported", "gemini-reported"]

    asyncio.run(scenario())


async def invoke(case, streaming, *, payload=None, frames=None, status=200):
    calls = []

    def respond(request):
        calls.append(request)
        if streaming and status == 200:
            return httpx.Response(200, stream=Chunks(case["frames"] if frames is None else frames))
        return httpx.Response(status, json=case["response"] if payload is None else payload)

    from flowagent.core.contracts import FlowAgentCoreError

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = make_model(case, client)
        events, error = [], None
        try:
            if streaming:
                async for event in model.stream(MESSAGES, [], {}):
                    events.append(event)
            else:
                events = [await model.complete(MESSAGES, [], {})]
        except FlowAgentCoreError as exc:
            error = exc

    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST"
    assert request.url.raw_path.decode() == (case.get("stream_path", case["path"]) if streaming else case["path"])
    assert {h: request.headers[h] for h in ("authorization", "anthropic-version", "x-api-key", "x-goog-api-key")
            if h in request.headers} == case["headers"]
    body = dict(case["body"])
    if case["protocol"] != "gemini":
        body["stream"] = streaming
    assert json.loads(request.content) == body
    return events, error


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["protocol"])
@pytest.mark.parametrize("streaming", [False, True])
def test_protocol_native_shape_and_terminal(case, streaming):
    events, error = asyncio.run(invoke(case, streaming))
    assert error is None
    result, = [event for event in events if event.kind == "completed"]
    assert (result.text, result.finish_reason, result.raw_finish_reason) == ("甲乙", "stop", case["finish"])
    assert result.actual_model == case["actual_model"]
    assert result.usage == case["usage"]
    if streaming:
        assert [event.text for event in events[:-1]] == ["甲", "乙"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["protocol"])
@pytest.mark.parametrize("streaming", [False, True])
def test_output_limit_with_or_without_body(case, streaming):
    raw = json.dumps(case["frames"] if streaming else case["response"], ensure_ascii=False)
    raw = raw.replace(f'"{case["finish"]}"', f'"{case["limit"]}"')
    field = "frames" if streaming else "payload"
    events, error = asyncio.run(invoke(case, streaming, **{field: json.loads(raw)}))
    assert error is None and events[-1].finish_reason == "output_limit"
    empty = raw.replace("甲", "").replace("乙", "")
    _, error = asyncio.run(invoke(case, streaming, **{field: json.loads(empty)}))
    assert error.upstream_code == "empty_output"
    assert error.model_event.raw_finish_reason == case["limit"]


# 严格配对协议用例与断流位置，确保每个协议都参加校验。
@pytest.mark.parametrize(("case", "count"), list(zip(CASES, (2, 3, 1), strict=True)), ids=["openai", "claude", "gemini"])
def test_early_eof_and_input_limit_are_distinct(case, count):
    events, error = asyncio.run(invoke(case, True, frames=case["frames"][:count]))
    assert [event.text for event in events] == ["甲"]
    assert error.upstream_code == "stream_interrupted"
    _, error = asyncio.run(invoke(case, False, payload=case["context_error"], status=400))
    assert error.code.value == "CONTEXT_LIMIT_EXCEEDED"
    _, error = asyncio.run(invoke(case, False, payload={"error": {"message": "invalid parameter"}}, status=400))
    assert error.upstream_code == "upstream_http_400"


def test_claude_stream_error_is_sanitized():
    case = CASES[1]
    events, error = asyncio.run(invoke(case, True, frames=[*case["frames"][:3], case["stream_error"]]))
    assert [event.text for event in events] == ["甲"]
    assert error.upstream_code == "overloaded_error"
    assert CONTRACT["api_key"] not in str(error)
