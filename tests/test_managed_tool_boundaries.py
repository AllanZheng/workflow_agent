"""WG、OA、RN 组合回归。使用真实托管路由和 SDK 请求，传输单独隔离。"""

import asyncio
from contextlib import asynccontextmanager
import json
import re
import secrets

import httpx
import pytest

from flowagent.adapters.http import build_http_app
from flowagent.core.context import Budget
from tests.test_gap_contract import contracts
from tests.test_managed_text_chat import CASES, CONFIG, envelope, frame, sse
from tests.test_managed_tool_chat import REF, SCHEMA, TOOL
from tests.test_managed_tool_model import call, packet

pytestmark = pytest.mark.anyio
GATEWAY = "http://gateway.invalid/mcp/gateway"


@pytest.fixture
def anyio_backend():
    """与独立服务一致使用 asyncio。"""
    return "asyncio"


def request_for(name):
    """两条同名工具的任务使用不同关联号和不同模型、网关凭据。"""
    data = envelope(CASES[0], "http://model.invalid", deadline=15000) | contracts()["required"]
    data.update(correlation_id=name, gateway={"url": GATEWAY, "token": "gateway-" + name, "tools": [TOOL]})
    data["model_connection"].update(auth_mode="api_key", api_key="model-" + name, input_token_limit=32768)
    return data


@asynccontextmanager
async def managed(monkeypatch, respond):
    """只替换网络层，保留每个 Run 的独立 httpx 客户端。"""
    app = build_http_app({"config_path": CONFIG, "gateway_url": GATEWAY})
    real = httpx.AsyncClient
    owned = []

    def create(**options):
        """每个连接仍单独关闭，禁止使用共享认证状态。"""
        client = real(**{**options, "transport": httpx.MockTransport(respond)})
        owned.append(client)
        return client

    async with real(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        monkeypatch.setattr(httpx, "AsyncClient", create)
        yield client
    assert owned and all(c.is_closed for c in owned)


def stream(*parts):
    """构造带用量尾包和明确结束标志的模型流。"""
    usage = {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 6}}
    return httpx.Response(200, text="".join(frame(part) for part in (*parts, usage, "[DONE]")),
                          headers={"content-type": "text/event-stream"})


class Trace:
    """分别记录每个连接实际抵达的请求和模型侧配对情况。"""

    def __init__(self, mode):
        self.mode = mode
        self.calls, self.models, self.values, self.lists = [], [], {}, []
        self.both = asyncio.Event()
        self.timeouts = []
        self.now = 0.0

    async def __call__(self, request):
        """按真实 HTTP 认证头与目标地址辨别请求来源。"""
        body = json.loads(request.content)
        label = request.headers["Authorization"].removeprefix("Bearer ")
        if request.url.host == "gateway.invalid":
            assert label.startswith("gateway-") and "model-" not in request.content.decode()
            name = label.removeprefix("gateway-")
            if body["method"] == "tools/list":
                self.lists.append(name)
                result = {"tools": [{"name": TOOL, "inputSchema": SCHEMA,
                                      "annotations": {"readOnlyHint": True, "destructiveHint": False}}]}
            else:
                assert body["method"] == "tools/call"
                params = body["params"]
                self.calls.append((name, params))
                if self.mode == "concurrent":
                    if len(self.calls) == 2:
                        self.both.set()
                    await asyncio.wait_for(self.both.wait(), 5)
                if self.mode == "disconnect":
                    raise httpx.ReadError("lost after dispatch", request=request)
                if self.mode == "timeout":
                    raise httpx.ReadTimeout("timeout after dispatch", request=request)
                value = secrets.token_hex(8)
                self.values.setdefault(name, []).append(value)
                result = {"isError": False, "structuredContent": {"value": value}}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        assert request.url.host == "model.invalid"
        assert label.startswith("model-") and "gateway-" not in request.content.decode()
        name = label.removeprefix("model-")
        self.models.append((name, body))
        self.timeouts.append(request.extensions["timeout"]["read"])
        if self.mode == "retry" and len(self.models) == 1:
            self.now += 1.25
            return httpx.Response(503, json={"error": {"message": "retry"}})
        if body["messages"][-1]["role"] == "tool":
            tools = [m for m in body["messages"] if m["role"] == "tool"]
            assert len(tools) == len(self.values[name])
            fields = []
            for index, (tool, value) in enumerate(zip(tools, self.values[name])):
                assert tool["tool_call_id"] == f"c{index}" and value in tool["content"]
                fields.append(value + " " + REF.search(tool["content"])[0])
            return stream(packet(text=" ".join(fields), finish="stop"))
        if self.mode in ("repeat", "conflict"):
            return self.pair()
        return stream(packet([call(0, "c0", TOOL, '{"snapshot_id":"S-42"}')], finish="tool_calls"))

    def pair(self):
        """打乱下标并追加参数，再用相同或冲突的完整尾帧确认整批行为。"""
        first = [call(i, f"c{i}", TOOL, '{"snapshot_id":"') for i in (1, 0)]
        tail = [call(i, None, None, 'S-4' + str(i + 2) + '"}') for i in (0, 1)]
        calls = [call(i, f"c{i}", TOOL, json.dumps({"snapshot_id": f"S-4{i + 2}"}, separators=(",", ":")))
                 for i in (0, 1)]
        if self.mode == "conflict":
            calls[1]["function"]["arguments"] = '{"snapshot_id":"wrong"}'
        end = packet(calls, field="message", finish="tool_calls")
        return stream(packet(first), packet(tail), end, end)


async def result(client, name):
    """一次请求有且仅有一个终态，失败不允许出现正文。"""
    reply = await client.post("/runs/stream", json=request_for(name))
    assert reply.status_code == 200
    frames = [item async for item in sse(reply)]
    final, = [item["data"]["result"] for item in frames if item["kind"] == "run.finished"]
    text = "".join(item["data"]["text"] for item in frames if item["kind"] == "text.delta")
    assert text == (final["reply"] or "")
    assert not re.search("gateway-|model-abc", reply.text)
    return final

@pytest.mark.parametrize("mode", ["repeat", "conflict"])
async def test_interleaved_batch_is_committed_once_or_not_at_all(monkeypatch, mode):
    """双项同名查询分片交错，冲突时在整批预检前失败。"""
    trace = Trace(mode)
    async with managed(monkeypatch, trace) as client:
        final = await result(client, "abc")
    if mode == "conflict":
        assert final["status"] == "failed" and not trace.calls and len(trace.models) == 1
        return
    assert final["status"] == "completed"
    assert [params["arguments"] for _, params in trace.calls] == [{"snapshot_id": "S-42"}, {"snapshot_id": "S-43"}]
    refs = [params["_meta"]["gap/toolCallId"] for _, params in trace.calls]
    assert len(set(refs)) == 2 and not set(refs).intersection({"c0", "c1"})
    assert refs == [c["call_ref"] for c in final["tool_calls"]]
    assert len(trace.models) == 2
    assert [final["usage"][k] for k in ("tokens_in", "tokens_out", "mcp_attempts")] == [8, 12, 2]


@pytest.mark.parametrize("mode", ["timeout", "disconnect"])
async def test_after_send_failure_readback_never_redispatches(monkeypatch, mode):
    """网关已经收到请求，传输层失联只允许复查，不发布成功来源。"""
    trace = Trace(mode)
    async with managed(monkeypatch, trace) as client:
        final = await result(client, "abc")
        for _ in range(2):
            rec = (await client.get("/runs/by-correlation/abc")).json()
            assert rec["exited"] and rec["native_id"] == final["run_id"]
            assert not rec["text"] and rec["error"] == "unknown"
            call_row, = rec["tool_calls"]
            assert call_row["status"] == "unknown" and not call_row.get("source_ref")
    assert len(trace.models) == len(trace.calls) == final["usage"]["mcp_attempts"] == 1


async def test_concurrent_same_alias_isolated_runs(monkeypatch):
    """相同目录、不同令牌的查询在服务端重叠，两条成功回执不得串用。"""
    trace = Trace("concurrent")
    async with managed(monkeypatch, trace) as client:
        a, b = await asyncio.gather(result(client, "abc"), result(client, "xyz"))
        assert trace.both.is_set() and sorted(trace.lists) == ["abc", "xyz"]
        assert len(trace.calls) == 2 and len(trace.models) == 4
        assert a["tool_calls"][0]["source_ref"] != b["tool_calls"][0]["source_ref"]
        for key, other, response in (("abc", "xyz", a), ("xyz", "abc", b)):
            rec = (await client.get("/runs/by-correlation/" + key)).json()
            assert rec["native_id"] == response["run_id"] and rec["exited"]
            assert rec["usage"]["mcp_attempts"] == 1 and rec["usage"]["model_requests"] == 2
            assert response["status"] == "completed" and rec["text"] == response["reply"]
            assert trace.values[key][0] in rec["text"] and trace.values[other][0] not in rec["text"]


async def test_retry_preserves_original_deadline(monkeypatch):
    """首轮 503 消耗的时间不能在重试和总结请求中补回。"""
    trace = Trace("retry")
    original = Budget.__init__

    def with_clock(self, **kwargs):
        """只改变注入的可控时钟，不替换实际预算扣减。"""
        original(self, **{**kwargs, "clock": lambda: trace.now})

    monkeypatch.setattr(Budget, "__init__", with_clock)
    async with managed(monkeypatch, trace) as client:
        final = await result(client, "abc")
    assert final["status"] == "completed" and final["usage"]["model_retries"] == 1
    assert len(trace.calls) == 1 and len(trace.timeouts) == 3
    assert trace.timeouts[1] == trace.timeouts[2] == pytest.approx(trace.timeouts[0] - 1.25)
